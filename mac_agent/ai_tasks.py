"""Incremental, platform-neutral readers for local AI task status."""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import ntpath
import os
from pathlib import Path
import re
import stat
import sys
from threading import Event, Lock, Thread, current_thread
import time
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import UUID


POLL_SECONDS = 3
RESCAN_SECONDS = 60
_HEAD = 64 * 1024
_TAIL = 512 * 1024
_FILE_BYTES = 1024 * 1024
_POLL_BYTES = 4 * _FILE_BYTES
_SKIP_GROWTH = 8 * _FILE_BYTES
_SCAN_LIMIT = 200
_TASK_LIMIT = 50
QUIET_SECONDS = 120
STALE_SECONDS = 1800
_IDS = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ORDER = {"needs_user": 0, "running": 1, "error": 2, "completed": 3}
_CODEX_CONTEXT = re.compile(
    r"# AGENTS\.md|<environment_context|<user_instructions"
    r"|<(?=[a-z0-9_-]*(?:context|instructions))[a-z_][a-z0-9_-]*(?:\s[^>]*|/?)>"
)
_CLAUDE_CONTEXT = re.compile(
    r"Caveat:|<command-|<local-command"
    r"|<(?=[a-z0-9_-]*(?:task-notification|command-|local-command|system-reminder|bash-))"
    r"[a-z_][a-z0-9_-]*(?=[\s/>]|$)"
)
HOOK_EVENTS = ("UserPromptSubmit", "PermissionRequest", "Notification", "Stop", "StopFailure", "SessionEnd")
_QUESTION_TOOLS = {"request_user_input", "ask_user", "askuserquestion", "ask_user_question"}
_PATH_PREFIX = r"(?:file://|[a-z]:[/\\]|[/\\]{2}|~/|/)"
_TITLE_TOKEN = re.compile(
    rf"""(?<![\w/\\])(?:"{_PATH_PREFIX}[^"\r\n]+"|'{_PATH_PREFIX}[^'\r\n]+'|"""
    r"""[a-z][a-z\d+.-]*://[^\s<>"\x60]+|"""
    rf"""{_PATH_PREFIX}[^\s<>"'\x60]*"""
    r"""(?: +[\w.()\[\]\-]+(?: +[\w.()\[\]\-]+){0,3}[/\\][^\s<>"'\x60]*)*)""",
    re.IGNORECASE,
)


def default_hook_events_path() -> Path:
    if sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        root = Path.home() / "Library" / "Application Support"
    return root / "Vitals" / "claude-hook-events.jsonl"


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def _identifier(value):
    return value if isinstance(value, str) and _IDS.fullmatch(value) else None


def _basename(value):
    if isinstance(value, str):
        _, path = ntpath.splitdrive(value)
        return ntpath.basename(path.rstrip("/\\"))
    return ""


def _object(value):
    return value if isinstance(value, dict) else {}


def _blocks(value):
    return (_object(block) for block in value) if isinstance(value, list) else ()


def sanitize_title(value):
    def replace(match):
        raw = match[0]
        quoted = raw[0] in "\"'"
        token = raw[1:-1] if quoted else raw
        suffix = ""
        if re.match(r"^[a-z][a-z\d+.-]*://", token, re.IGNORECASE):
            try:
                url = urlsplit(token)
            except ValueError:
                return ""
            if url.scheme.lower() == "file":
                token = unquote(url.path)
            elif len(url.scheme) > 1 or "@" in url.netloc:
                return urlunsplit((url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, "", ""))
        elif not quoted:
            path = token.rstrip(".!,:;)]}")
            suffix = token[len(path):]
            token = path
        name = _basename(token) or token.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        return name + suffix

    if value is None:
        return None
    value = " ".join(_TITLE_TOKEN.sub(replace, value).split())
    value = "".join(char for char in value if char.isprintable())
    return (value[:40] + "…" if len(value) > 40 else value) or None


def _title(value, synthetic):
    if isinstance(value, list):
        texts = [block["text"].lstrip() for block in _blocks(value) if isinstance(block.get("text"), str)]
        if synthetic.match(next((text for text in texts if text), "")):
            return None
        value = " ".join(text for text in texts if not synthetic.match(text))
    if not isinstance(value, str) or synthetic.match(value.lstrip()):
        return None
    return sanitize_title(value)


def _timestamp(value, fallback=None):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OSError, OverflowError):
            return fallback
    if type(value) in (float, int) and 0 <= value < 10**15:
        return value / 1000 if value >= 10**11 else value
    return fallback


def _client(value):
    value = value.lower() if isinstance(value, str) else ""
    if "desktop" in value:
        return "desktop"
    if "cli" in value:
        return "cli"
    if any(tag in value for tag in ("ide", "vscode", "jetbrains")):
        return "ide"
    return "unknown"


def _json(line):
    try:
        return _object(json.loads(line))
    except (ValueError, RecursionError):
        return {}


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _file_stat(path):
    try:
        info = path.stat(follow_symlinks=False)
        if stat.S_ISREG(info.st_mode):
            return info
    except OSError:
        pass
    return None


class _ReadBudget:
    def __init__(self):
        self.remaining = _POLL_BYTES

    def read(self, stream, size):
        data = stream.read(min(size, self.remaining))
        self.remaining -= len(data)
        return data


class _Tail:
    def __init__(self):
        self.signature = None
        self.offset = 0
        self.partial = b""
        self.discard = False
        self.anchor = b""

    def read(self, path, info, record, reset, budget):
        signature = _signature(info)
        available = min(budget.remaining, _FILE_BYTES)
        if available <= 64 or signature == self.signature and self.offset >= info.st_size:
            return
        try:
            with path.open("rb") as stream:
                actual = os.fstat(stream.fileno())
                if _signature(actual)[:2] != signature[:2]:
                    return  # A replacement raced the stat. Retry on the next poll.
                size = actual.st_size
                replaced = (self.signature is None or self.signature[:2] != signature[:2]
                            or size < self.signature[2] or size - self.signature[2] > _SKIP_GROWTH)
                if not replaced and self.anchor:
                    stream.seek(self.offset - len(self.anchor))
                    old_anchor = budget.read(stream, len(self.anchor))
                    available -= len(old_anchor)
                    replaced = old_anchor != self.anchor
                if replaced:
                    if available < min(size, _HEAD + _TAIL):
                        return
                    self.offset, self.partial, self.discard = 0, b"", False
                    self.anchor = b""
                    reset()
                    if size > _HEAD + _TAIL:
                        head = budget.read(stream, _HEAD)
                        available -= len(head)
                        self._consume(head, record, info.st_mtime, metadata_only=True)
                        # A leading fragment fails JSON parsing. A complete
                        # record aligned with the boundary can still be used.
                        stream.seek(size - _TAIL)
                        self.offset = stream.tell()
                        self.partial, self.discard = b"", False
                stream.seek(self.offset)
                while self.offset < size and available > 0:
                    chunk = budget.read(stream, min(_HEAD, size - self.offset, available))
                    if not chunk:
                        break
                    available -= len(chunk)
                    self.offset += len(chunk)
                    self.anchor = (self.anchor + chunk[-64:])[-64:]
                    self._consume(chunk, record, info.st_mtime)
                self.signature = _signature(actual)
        except OSError:
            pass

    def _consume(self, chunk, record, fallback, metadata_only=False):
        lines = (self.partial + chunk).split(b"\n")
        self.partial = lines.pop()
        if lines and self.discard:
            self.discard = False
            lines.pop(0)
        for line in lines:
            if line and len(line) <= _TAIL:
                value = _json(line)
                if value:
                    record(value, fallback, metadata_only)
        if len(self.partial) > _TAIL:
            self.partial, self.discard = b"", True


@dataclass
class _Session:
    tool: str
    session_id: str = ""
    project: str = ""
    client: str = "unknown"
    title: str | None = None
    title_priority: int = 0
    hidden: bool = False
    turn_id: str | None = None
    started: float | None = None
    activity: float = 0
    ended: float | None = None
    state: str | None = None
    detail: str | None = None
    tools: dict = field(default_factory=dict)
    agent_question: bool = False
    inferred_start: bool = False
    tool_names: dict = field(default_factory=dict)
    tool_results: deque = field(default_factory=lambda: deque(maxlen=512))
    terminal: float | None = None
    recovering: bool = False

    def start(self, stamp, turn_id=None, *, inferred=False):
        self.started, self.turn_id = stamp, turn_id
        self.inferred_start = inferred
        self.state, self.detail, self.ended = "running", None, None
        self.tools.clear()
        self.tool_names.clear()
        self.agent_question = False

    def finish(self, stamp, state, detail=None):
        self.state, self.detail, self.ended = state, detail, stamp
        self.terminal = stamp
        self.inferred_start = False
        self.tools.clear()
        self.tool_names.clear()
        self.agent_question = False

    def codex(self, record, fallback, metadata_only):
        kind = record.get("type")
        payload = _object(record.get("payload"))
        event = payload.get("type")
        if metadata_only:
            self.recovering = True
        if kind == "session_meta":
            self.session_id = _identifier(payload.get("id")) or _identifier(payload.get("session_id")) or ""
            self.project = _basename(payload.get("cwd"))
            source, origin = payload.get("source"), payload.get("originator")
            self.hidden = isinstance(source, dict) or source == "subagent"
            if origin == "vitals":
                self.client = "vitals"
                self.title = None
            elif source == "exec":
                self.client = "exec"
            elif isinstance(origin, str) and "desktop" in origin.lower():
                self.client = "desktop"
            elif source in ("cli", "vscode"):
                self.client = "ide" if source == "vscode" else source
            return
        if self.hidden:
            return
        item = _object(payload.get("item"))
        turn = payload.get("turn_id") or item.get("turn_id") or record.get("turn_id")
        root = payload.get("root_turn_id") or item.get("root_turn_id") or record.get("root_turn_id")
        if root and turn and root != turn:
            return
        turn = root or turn
        lifecycle = kind == "event_msg" and event in ("task_started", "task_complete", "turn_aborted")
        different_turn = self.turn_id and turn and turn != self.turn_id
        if different_turn:
            if lifecycle and event != "task_started" and self.state == "running":
                return
            if not lifecycle and (self.state == "running" or kind not in ("turn_context", "event_msg", "response_item")):
                return
        if event != "item_completed" or kind != "event_msg":
            item = {}
        user = None
        if item.get("type") == "UserMessage":
            user = _title(item.get("text", item.get("content", item.get("message"))), _CODEX_CONTEXT)
            priority = 3
        elif kind == "event_msg" and event == "user_message":
            user = _title(payload.get("message"), _CODEX_CONTEXT)
            priority = 2
        elif kind == "response_item" and event == "message" and payload.get("role") == "user":
            user = _title(payload.get("content"), _CODEX_CONTEXT)
            priority = 1
        if user and self.client != "vitals" and priority > self.title_priority:
            self.title, self.title_priority = user, priority
        if metadata_only:
            return
        stamp = _timestamp(record.get("timestamp"), fallback)
        if lifecycle and event == "task_started":
            started = _timestamp(payload.get("started_at"), stamp)
            if self.state != "running" or not turn or self.turn_id != turn or self.inferred_start:
                self.start(started, turn)
        elif lifecycle:
            ended = _timestamp(payload.get("completed_at"), stamp)
            ended = _timestamp(payload.get("completed_at_ms"), ended)
            if different_turn and self.ended is not None and ended < self.ended:
                return
            started = _timestamp(payload.get("started_at"))
            started = _timestamp(payload.get("started_at_ms"), started)
            duration = payload.get("duration_ms", payload.get("duration"))
            if started is None and type(duration) in (int, float) and 0 <= duration <= ended * 1000:
                started = ended - duration / 1000
            if started is not None or different_turn:
                self.started = started
            self.turn_id = turn or self.turn_id
            if event == "turn_aborted":
                self.finish(ended, "error", "interrupted")
            elif payload.get("error") is not None or payload.get("status") in ("failed", "blocked"):
                self.finish(ended, "error", "failed")
            else:
                if self.client == "vitals" and self.agent_question:
                    self.finish(ended, "error", "interrupted")
                else:
                    self.finish(ended, "completed")
            stamp = ended
        elif (turn and (self.state is None or different_turn)
              or self.recovering and self.state is None and (
                  kind == "response_item" or event in ("agent_message", "item_started", "item_completed"))):
            self.start(stamp, turn, inferred=True)
        elif turn and self.state == "running" and not self.turn_id:
            self.turn_id = turn
        if self.inferred_start:
            self.started = min(self.started, stamp)
        if self.state == "running" or lifecycle:
            self.activity = max(self.activity, stamp)
        if user:
            self.agent_question = False
        if kind == "event_msg":
            if self.client == "vitals" and event == "agent_message" and payload.get("questions"):
                self.agent_question = True
            if item.get("type") == "AgentMessage" or event == "request_user_input":
                if event == "request_user_input" and isinstance(payload.get("call_id"), str):
                    self.tools[payload["call_id"]] = True
                    return
                questions = (payload if event == "request_user_input" else item).get("questions")
                if isinstance(questions, list) and questions:
                    self.agent_question = True
        elif kind == "response_item":
            name, call_id = payload.get("name"), payload.get("call_id")
            if not isinstance(call_id, str):
                return
            if (event in ("function_call", "custom_tool_call") and isinstance(name, str)
                    and name.lower() in _QUESTION_TOOLS):
                self.tools[call_id] = True
            elif event in ("function_call_output", "custom_tool_call_output"):
                self.tools.pop(call_id, None)

    def claude(self, record, fallback, metadata_only):
        if record.get("isSidechain"):
            return
        self.session_id = self.session_id or _identifier(record.get("sessionId")) or ""
        self.project = self.project or _basename(record.get("cwd"))
        if self.client == "unknown":
            self.client = _client(record.get("entrypoint"))
        kind = record.get("type")
        message = _object(record.get("message"))
        content = message.get("content")
        blocks = list(_blocks(content))
        stop = message.get("stop_reason") or record.get("stop_reason")
        interruption_marker = False
        if kind == "user":
            text = content if isinstance(content, str) else next((
                block["text"] for block in blocks
                if isinstance(block.get("text"), str) and block["text"].strip()
            ), "")
            interruption_marker = text.lstrip().startswith("[Request interrupted by user")
        visible_user = (kind == "user" and not (record.get("isMeta") or record.get("isCompactSummary"))
                        and not interruption_marker
                        and not any(block.get("type") == "tool_result" for block in blocks))
        prompt = visible_user and _title(content, _CLAUDE_CONTEXT)
        if prompt and self.title is None:
            self.title = prompt
        if metadata_only:
            return
        stamp = _timestamp(record.get("timestamp"), fallback)
        interrupted = any(record.get(flag) or message.get(flag)
                          for flag in ("interruptedByCancel", "interruptedByShutdown"))
        api_error = record.get("isApiErrorMessage") or message.get("isApiErrorMessage")
        if interrupted:
            self.finish(stamp, "error", "interrupted")
        elif interruption_marker:
            if self.state == "running":
                self.finish(stamp, "error", "interrupted")
        elif kind == "assistant" and api_error:
            self.finish(stamp, "error", "failed")
        elif kind == "assistant" and stop == "end_turn":
            self.finish(stamp, "completed")
        elif prompt:
            self.start(stamp)
        else:
            tool_activity = []
            for block in blocks:
                if block.get("type") == "tool_use" and (tool_id := _identifier(block.get("id"))):
                    name = block.get("name")
                    tool_activity.append((tool_id, name if isinstance(name, str) and len(name) <= 128 else None, True))
                elif block.get("type") == "tool_result" and (tool_id := _identifier(block.get("tool_use_id"))):
                    name = block.get("tool_name")
                    tool_activity.append((tool_id, name if isinstance(name, str) and len(name) <= 128 else None, False))
            if tool_activity or (kind == "assistant" and self.detail == "failed"):
                if self.state != "running":
                    previous_start = self.started if self.detail == "failed" else None
                    self.start(previous_start if previous_start is not None else stamp)
                for tool_id, name, is_call in tool_activity:
                    if is_call:
                        self.tools[tool_id] = name in ("AskUserQuestion", "ExitPlanMode")
                        self.tool_names[tool_id] = name
                    else:
                        self.tools.pop(tool_id, None)
                        self.tool_results.append((stamp, tool_id, self.tool_names.pop(tool_id, name)))
        self.activity = max(self.activity, stamp)


@dataclass
class _Transcript:
    tool: str
    tail: _Tail = field(default_factory=_Tail)
    session: _Session = field(init=False)

    def __post_init__(self):
        self.reset()

    def reset(self):
        self.session = _Session(self.tool)

    def read(self, path, info, budget):
        def record(value, fallback, metadata_only):
            if self.tool == "codex":
                self.session.codex(value, fallback, metadata_only)
            else:
                self.session.claude(value, fallback, metadata_only)

        self.tail.read(path, info, record, self.reset, budget)


def _entries(path, *, directory):
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if (entry.is_dir(follow_symlinks=False) if directory
                        else entry.is_file(follow_symlinks=False)):
                    yield Path(entry.path)
    except OSError:
        return


def _codex_paths(home, now):
    today = datetime.fromtimestamp(now).date()
    for date in (today, today - timedelta(days=1)):
        directory = _codex_day(home, date)
        yield from sorted((path for path in _entries(directory, directory=False)
                           if path.name.startswith("rollout-") and path.suffix == ".jsonl"), reverse=True)


def _codex_day(home, date):
    return home / "sessions" / f"{date.year:04d}" / f"{date.month:02d}" / f"{date.day:02d}"


def _indexed_codex_paths(home, cutoff, budget):
    try:
        with (home / "session_index.jsonl").open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            stream.seek(max(0, size - min(budget.remaining, _TAIL)))
            lines = budget.read(stream, _TAIL).splitlines()
    except OSError:
        return
    recent = {}
    for line in lines:
        row = _json(line)
        session_id = _identifier(row.get("id"))
        updated = _timestamp(row.get("updated_at"))
        if session_id and updated is not None and updated >= cutoff:
            recent[session_id] = max(updated, recent.get(session_id, 0))
    unresolved = set()
    for session_id in sorted(recent, key=recent.get, reverse=True)[:_TASK_LIMIT]:
        try:
            session_uuid = UUID(session_id)
            if session_uuid.version != 7:
                raise ValueError
            date = datetime.fromtimestamp((session_uuid.int >> 80) / 1000).date()
        except (ValueError, OSError, OverflowError):
            unresolved.add(session_id)
            continue
        for day in (date, date - timedelta(days=1), date + timedelta(days=1)):
            yield from _codex_matches(_codex_day(home, day), {session_id})
    # Legacy rollouts can have IDs without a creation date.
    if unresolved:
        days = (_entries(month, directory=True)
                for year in sorted(_entries(home / "sessions", directory=True), reverse=True)
                for month in sorted(_entries(year, directory=True), reverse=True))
        remaining = 366
        for month_days in days:
            for day in sorted(month_days, reverse=True):
                for path in _codex_matches(day, unresolved):
                    yield path
                    unresolved.difference_update(session for session in tuple(unresolved)
                                                 if path.stem.endswith("-" + session))
                remaining -= 1
                if not unresolved or not remaining:
                    return


def _codex_matches(directory, session_ids):
    for path in _entries(directory, directory=False):
        if (path.name.startswith("rollout-") and path.suffix == ".jsonl"
                and any(path.stem.endswith("-" + session) for session in session_ids)):
            yield path


def _pid_alive(pid):
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


class AiTaskCollector:
    def __init__(self, *, device_id: str, device_name: str, codex: bool = True, claude_code: bool = True,
                 retention_hours: int = 12, codex_home: Path | None = None, claude_home: Path | None = None,
                 hook_events_path: Path | None = None, clock=time.time):
        self._device_id, self._device_name = device_id, device_name
        self._codex_home = (codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")).expanduser()
        self._claude_home = claude_home or _claude_home()
        self._hooks_path = hook_events_path or default_hook_events_path()
        self._clock = clock
        self._lock = Lock()
        self._poll_lock = Lock()
        self._files = {}
        self._hook_tails = {}
        self._hooks = {}
        self._sidecars = {}
        self._cursor = 0
        self._claude_projects = {}
        self._next_scan = float("-inf")
        self._snapshot = []
        self._closed = False
        self._settings = (codex, claude_code, retention_hours)
        self._active_settings = None

    def configure(self, *, codex: bool, claude_code: bool, retention_hours: int) -> None:
        with self._lock:
            settings = codex, claude_code, retention_hours
            if not self._closed:
                self._settings = settings

    def _apply_settings(self, settings):
        if settings == self._active_settings:
            return
        codex, claude, _ = settings
        self._active_settings = settings
        self._next_scan, self._cursor = float("-inf"), 0
        enabled = {"codex": codex, "claude_code": claude}
        self._files = {path: reader for path, reader in self._files.items() if enabled[reader.tool]}
        self._claude_projects.clear()
        if not claude:
            self._hook_tails.clear()
            self._hooks.clear()
            self._sidecars.clear()

    def _new_claude_paths(self, stopping):
        projects = {}
        for directory in _entries(self._claude_home / "projects", directory=True):
            if stopping():
                return
            try:
                info = directory.stat(follow_symlinks=False)
            except OSError:
                continue
            stamp = info.st_ino, info.st_mtime_ns
            old_stamp, old_paths = self._claude_projects.get(directory, (None, set()))
            if stamp == old_stamp:
                projects[directory] = stamp, old_paths
                continue
            paths = set()
            for path in _entries(directory, directory=False):
                if stopping():
                    return
                if path.suffix != ".jsonl":
                    continue
                paths.add(path)
                if path not in old_paths and path not in self._files:
                    yield path
            projects[directory] = stamp, paths
        self._claude_projects = projects

    def _discover(self, now, cutoff, budget, stopping):
        codex, claude, _ = self._active_settings
        discovered = {}
        if claude:
            for path in self._new_claude_paths(stopping):
                info = _file_stat(path)
                if info is not None and info.st_mtime >= cutoff:
                    self._files[path] = _Transcript("claude_code")
                    discovered[path] = info
        indexed = set(_indexed_codex_paths(self._codex_home, cutoff, budget)) if codex and not stopping() else set()
        candidates = [path for path in _codex_paths(self._codex_home, now)
                      if path not in self._files and path not in indexed] if codex else []
        prioritized = [path for path in sorted(indexed) if path not in self._files][:_SCAN_LIMIT]
        if self._cursor >= len(candidates):
            self._cursor = 0
        count = _SCAN_LIMIT - len(prioritized)
        batch = candidates[self._cursor:self._cursor + count]
        found = 0
        for path in prioritized + batch:
            if stopping():
                break
            info = _file_stat(path)
            if info is not None and info.st_mtime >= cutoff:
                self._files[path] = _Transcript("codex")
                discovered[path] = info
                found += path not in indexed
        self._cursor += len(batch) - found
        self._next_scan = now + RESCAN_SECONDS
        return discovered

    def _hook_record(self, record, fallback, metadata_only):
        event, session = record.get("event"), _identifier(record.get("session_id"))
        stamp = _timestamp(record.get("ts"))
        if metadata_only or session is None or stamp is None or event not in HOOK_EVENTS:
            return
        if event == "Notification" and record.get("notification_type") != "permission_prompt":
            return
        tool_name = record.get("tool_name")
        tool_name = tool_name if isinstance(tool_name, str) and len(tool_name) <= 128 else None
        tool_id = record.get("tool_use_id")
        tool_id = tool_id if isinstance(tool_id, str) and len(tool_id) <= 128 else None
        phase = {"SessionEnd": "end", "UserPromptSubmit": "prompt"}.get(event, "stop")
        if event in ("PermissionRequest", "Notification"):
            phase = "approval", tool_id, tool_name
        events = self._hooks.setdefault(session, {})
        if phase not in events or stamp >= events[phase][0]:
            events[phase] = stamp, event, _basename(record.get("cwd")), tool_id, tool_name

    def _poll_hooks(self, cutoff, budget):
        rotated = self._hooks_path.with_suffix(self._hooks_path.suffix + ".1")
        tails = {}
        for path in (rotated, self._hooks_path):
            info = _file_stat(path)
            if info is not None:
                identity = _signature(info)[:2]
                reader = self._hook_tails.get(identity) or _Tail()
                reader.read(path, info, self._hook_record, lambda: None, budget)
                tails[identity] = reader
        self._hook_tails = tails
        self._hooks = {session: events for session, events in self._hooks.items()
                       if events and max(value[0] for value in events.values()) >= cutoff}

    def _dead_sidecar(self, session_id, budget):
        path = self._claude_home / "sessions" / f"{session_id}.json"
        info = _file_stat(path)
        if info is None:
            self._sidecars.pop(session_id, None)
            return False
        signature = _signature(info)
        cached, pid = self._sidecars.get(session_id, (None, None))
        if cached != signature:
            if budget.remaining < min(info.st_size, _HEAD):
                return False
            try:
                with path.open("rb") as stream:
                    pid = _json(budget.read(stream, _HEAD)).get("pid")
            except OSError:
                return False
            self._sidecars[session_id] = signature, pid
        return type(pid) is int and 0 < pid < 2**31 and not _pid_alive(pid)

    def _task(self, session, now, cutoff, budget):
        state, detail = session.state, session.detail
        confidence = "inferred" if session.inferred_start else "confirmed"
        started, activity, ended = session.started, session.activity, session.ended
        project = session.project
        if session.tool == "claude_code":
            hooks = self._hooks.get(session.session_id, {})
            terminal = session.terminal if session.terminal is not None else float("-inf")
            for stamp, event, cwd, _, _ in sorted(hooks.values(), key=lambda value: (value[0], value[1] == "SessionEnd")):
                project = project or cwd
                if event in ("Stop", "StopFailure", "SessionEnd"):
                    terminal = max(terminal, stamp)
                if event in ("PermissionRequest", "Notification"):
                    continue
                if stamp < activity:
                    continue
                activity = stamp
                if event == "UserPromptSubmit":
                    started, state, detail, ended = stamp, "running", None, None
                elif event == "Stop":
                    state, detail, ended = "completed", None, stamp
                elif event == "StopFailure":
                    state, detail, ended = "error", "failed", stamp
                elif state == "completed":
                    continue
                elif state != "error":
                    state, detail, ended = "error", "interrupted", stamp
            for key, (stamp, event, _, tool_id, name) in list(hooks.items()):
                if event not in ("PermissionRequest", "Notification"):
                    continue
                matched = any(result_at >= stamp and (
                    result_id == tool_id if tool_id else name is None or result_name == name)
                              for result_at, result_id, result_name in session.tool_results)
                if stamp <= terminal or matched:
                    del hooks[key]
                else:
                    started, state, detail, ended = started or stamp, "needs_user", "approval", None
                    activity = max(activity, stamp)
        if state in ("running", "needs_user"):
            if session.client == "vitals":
                # Only the live hub can own such a turn. It replaces this fallback by id.
                state, detail, confidence, ended = "error", "interrupted", "inferred", activity
            elif session.tool == "claude_code" and self._dead_sidecar(session.session_id, budget):
                state, detail, confidence, ended = "error", "interrupted", "inferred", activity
            elif now - activity > STALE_SECONDS:
                state, detail, confidence, ended = "error", "stale", "inferred", activity + STALE_SECONDS
            elif state == "running":
                if session.agent_question or any(session.tools.values()):
                    state, detail, confidence = "needs_user", "question", "inferred"
                elif now - activity > QUIET_SECONDS:
                    detail, confidence = "quiet", "inferred"
        if state is None or (state in ("completed", "error") and (ended if ended is not None else activity) < cutoff):
            return None
        return {
            "id": f"{session.tool}:{self._device_id}:{session.session_id}", "tool": session.tool,
            "device_id": self._device_id, "device_name": self._device_name,
            "project": project, "title": session.title, "state": state, "detail": detail,
            "confidence": confidence, "client": session.client,
            "turn_started_at": int(started * 1000) if started is not None else None,
            "last_activity_at": int(activity * 1000),
            "ended_at": int(ended * 1000) if ended is not None else None,
        }

    def poll(self, stopped=lambda: False) -> bool:
        def stopping():
            return self._closed or stopped()

        with self._poll_lock:
            with self._lock:
                settings = self._settings
            if stopping():
                return False
            self._apply_settings(settings)
            now = self._clock()
            cutoff = now - settings[2] * 3600
            budget = _ReadBudget()
            if settings[1]:
                self._poll_hooks(cutoff, budget)
            discovered = self._discover(now, cutoff, budget, stopping) if now >= self._next_scan else {}
            sessions = {}
            for path, reader in list(self._files.items()):
                if stopping():
                    return False
                info = discovered.get(path) or _file_stat(path)
                if info is None or info.st_mtime + STALE_SECONDS < cutoff:
                    del self._files[path]
                    continue
                before = budget.remaining
                reader.read(path, info, budget)
                if budget.remaining != before:
                    # Give readers deferred by this poll's budget priority on the next one.
                    self._files[path] = self._files.pop(path)
                session = reader.session
                if session.session_id and not session.hidden:
                    key = session.tool, session.session_id
                    if key not in sessions or session.activity >= sessions[key].activity:
                        sessions[key] = session
            if settings[1]:
                for session_id in self._hooks:
                    sessions.setdefault(("claude_code", session_id), _Session("claude_code", session_id))
                self._sidecars = {session_id: cached for session_id, cached in self._sidecars.items()
                                  if ("claude_code", session_id) in sessions}
            tasks = []
            for session in sessions.values():
                if stopping():
                    return False
                if task := self._task(session, now, cutoff, budget):
                    tasks.append(task)
            tasks.sort(key=lambda task: (_ORDER[task["state"]], -task["last_activity_at"], task["id"]))
            tasks = tasks[:_TASK_LIMIT]
            with self._lock:
                if stopping() or settings != self._settings or tasks == self._snapshot:
                    return False
                self._snapshot = tasks
                return True

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [task.copy() for task in self._snapshot]

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._snapshot.clear()


class AiTaskRunner:
    """Poll and publish from a single daemon until stopped."""

    def __init__(self, collector: AiTaskCollector, on_change):
        self._collector, self._on_change = collector, on_change
        self._stopped = Event()
        self._thread_lock = Lock()
        self._thread = None

    def start(self) -> None:
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopped.clear()
            self._thread = Thread(target=self._run, name="vitals-ai-tasks", daemon=True)
            self._thread.start()

    def _run(self):
        first = True
        while not self._stopped.is_set():
            changed = self._collector.poll(self._stopped.is_set)
            if (first or changed) and not self._stopped.is_set():
                first = False
                self._on_change(self._collector.snapshot())
            self._stopped.wait(POLL_SECONDS)

    def stop(self, timeout: float = 2) -> None:
        with self._thread_lock:
            self._stopped.set()
            thread = self._thread
        if thread is not None and thread is not current_thread():
            thread.join(timeout)
