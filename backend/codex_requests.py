"""Translate the experimental Codex request types into immutable display snapshots."""
from dataclasses import dataclass
import json
import re
import secrets
import time
import unicodedata

from fastapi import HTTPException


COMMAND = "item/commandExecution/requestApproval"
FILE = "item/fileChange/requestApproval"
QUESTION = "item/tool/requestUserInput"
KINDS = {COMMAND: "command", FILE: "file", QUESTION: "question"}
OUTCOMES = {"accept": "accepted", "acceptForSession": "accepted_session", "decline": "declined"}


def now():
    return time.time_ns() // 1_000_000


def visible(value):
    if value is None:
        return None

    def char(c):
        if c in "\n\t":
            return c
        if (unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} or c in "\u034f\u115f\u1160\u3164\uffa0"
                or "\ufe00" <= c <= "\ufe0f" or "\U000e0100" <= c <= "\U000e01ef"):
            return f"\\u{ord(c):04x}" if ord(c) <= 65535 else f"\\U{ord(c):08x}"
        return c

    return "".join(map(char, value.replace("\r\n", "\n")))


_WRAPPER = re.compile(
    r"""(?P<quote>["']?)(?P<exe>[^"'\r\n]+?)(?P=quote)[ \t]+"""
    r"""(?P<flags>(?:-NoProfile[ \t]+)?-Command|/c)[ \t]+"""
    r"""(?:'(?P<single>(?:[^']|'')+)'|"(?P<double>[^"]+)"|(?P<plain>[\w./:\\-][\w./:\\ \t-]*))""",
    re.I | re.ASCII)


def inner_command(command):
    match = _WRAPPER.fullmatch(command)
    if not match:
        return None
    exe = match["exe"]
    if (not match["quote"] and re.search(r"\s", exe)) or re.search(r"[;&|<>]", exe):
        return None
    shell = exe.replace("\\", "/").split("/")[-1].lower().removesuffix(".exe")
    if shell not in ("powershell", "pwsh", "cmd") or (shell == "cmd") != (match["flags"].lower() == "/c"):
        return None
    return match["plain"] or match["double"] or match["single"].replace("''", "'")


def path_info(folder, value):
    path = folder / value
    try:
        if not path.is_absolute() or path.drive.startswith("\\\\"):
            raise ValueError
        full = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return dict(text=visible(str(path)), outside=True)
    if not full.is_relative_to(folder):
        return dict(text=visible(str(full)), outside=True)
    relative = full.relative_to(folder)
    return dict(text=visible(str(relative)), full=visible(str(path)), outside=False)


class Display:
    has_escapes = unsafe = False

    def __call__(self, value, *, sensitive=False):
        text = visible(value)
        if value is not None and text != value.replace("\r\n", "\n"):
            self.has_escapes = True
            self.unsafe |= sensitive
        return text


def displayed(value, limit, display, *, sensitive=False):
    """Bound escaped UTF-8 output and intermediate expansion."""
    parts = []
    offset = 0
    while offset < len(value) and limit > 0:
        end = min(offset + 4096, len(value))
        if value[end-1:end+1] == "\r\n":
            end += 1
        raw = display(value[offset:end], sensitive=sensitive).encode()
        parts.append(raw[:limit].decode(errors="ignore"))
        if len(raw) > limit:
            return "".join(parts), True
        limit -= len(raw)
        offset = end
    return "".join(parts), offset < len(value)


def limited(value, limit, display, *, sensitive=False):
    text, cut = displayed(value, limit, display, sensitive=sensitive)
    return text, limit + 1 if cut else len(text.encode())


def files(changes, display):
    result = []
    remaining = 256 * 1024
    for entry in changes:
        path = entry["path"]
        kind = entry["kind"]
        change = kind["type"]
        if change not in {"add", "update", "delete"} or not path:
            raise ValueError
        destination = kind.get("move_path")
        diff = entry["diff"]
        text, size = limited(diff, max(0, remaining), display)
        remaining -= size
        lines = diff.splitlines()
        added = len(lines) if change == "add" else sum(line.startswith("+") and not line.startswith("+++ ")
                                                        for line in lines)
        removed = len(lines) if change == "delete" else sum(line.startswith("-") and not line.startswith("--- ")
                                                             for line in lines)
        result.append(dict(path=display(path, sensitive=True), move_path=display(destination, sensitive=True),
                           change=change, added=added, removed=removed, diff=text))
    return result, remaining < 0


def extras(params, display, folders_by_index):
    result = []

    def folder(label, path):
        if isinstance(path, str) and path:
            folders_by_index[str(len(result))] = dict(label=display(label, sensitive=True), path=path)
        result.append(f"{label} {path}")

    if network := params.get("networkApprovalContext"):
        result.append(f"网络访问 {network['protocol']} {network['host']}")
    if root := params.get("grantRoot"):
        folder("本次会话可写入目录", root)
    permissions = params.get("additionalPermissions") or {}
    if permissions.get("network"):
        result.append("网络访问")
    folders = permissions.get("fileSystem") or {}
    for key, label in (("read", "读取"), ("write", "写入")):
        for path in folders.get(key) or []:
            folder(label, path)
    for entry in folders.get("entries") or []:
        path = entry["path"]
        value = path.get("path") or path.get("pattern") or json.dumps(path, ensure_ascii=False)
        if path.get("path"):
            folder(entry["access"], value)
        else:
            result.append(f"{entry['access']} {value}")
    if permissions.keys() - {"fileSystem", "network"} or folders.keys() - {"read", "write", "entries", "globScanMaxDepth"}:
        raise ValueError
    return [display(value, sensitive=True) for value in result]


def question(row, display):
    options = []
    for option in row.get("options") or []:
        if isinstance(option, str):
            option = {"label": option}
        key = secrets.token_urlsafe(18)
        options.append({"id": key, "label": display(option["label"]),
                        "description": display(option.get("description"))})
    return {"title": display(row.get("title") or row.get("header") or row["question"]),
            "description": display(row.get("question") if row.get("header") else row.get("description")),
            "options": options, "allow_text": not options or row.get("isOther", "title" in row)}


@dataclass
class Pending:
    rpc: int | str | None
    turn: str
    item: str
    view: dict
    params: dict
    generation: int
    keys: tuple = ()

    @classmethod
    def create(cls, method, rpc, params, changes=(), generation=0):
        kind = KINDS[method]
        command, truncated, rows, questions, keys = None, False, [], [], ()
        decisions = []
        display = Display()
        cwd = display(params.get("cwd"), sensitive=True)
        folders = {}
        extra = extras(params, display, folders)
        stdin = False
        if method == QUESTION:
            questions = [question(row, display) for row in params["questions"]]
            if not questions or any(row.get("isSecret") for row in params["questions"]):
                raise ValueError
            if rpc is not None:
                keys = tuple(row["id"] for row in params["questions"])
                if len(set(keys)) != len(keys):
                    raise ValueError
        else:
            advertised = params.get("availableDecisions")
            if advertised is not None and not isinstance(advertised, list):
                raise ValueError
            if method == COMMAND:
                if (params["kind"] not in ("command", "writeStdin") or params["environmentId"] not in (None, "local")
                        or not cwd or not cwd.strip()):
                    raise ValueError
                stdin = params["kind"] == "writeStdin"
                command, size = limited(params.get("command") or "", 32 * 1024, display, sensitive=True)
                truncated = size > 32 * 1024
                missing = not command.strip()
            else:
                rows, truncated = files(changes, display)
                missing = not rows or any(not f["diff"] for f in rows)
            if not (truncated or missing or stdin or display.unsafe):
                if advertised is None or "accept" in advertised:
                    decisions.append("accept")
                if advertised and "acceptForSession" in advertised:
                    decisions.append("acceptForSession")
            decisions.append("decline")
        view = dict(id=secrets.token_urlsafe(24), kind=kind, created_at=now(), decisions=decisions,
                    reason=display(params.get("reason")), command=command or None, cwd=cwd,
                    has_escapes=display.has_escapes, write_stdin=stdin,
                    extra_access=extra, extra_folders=folders, files=rows, questions=questions, truncated=truncated)
        if command and not (truncated or stdin) and (inner := inner_command(command)):
            view["inner_command"] = inner
        return cls(rpc, params["turnId"], params["itemId"], view, params, generation, keys)

    def answer(self, body):
        if self.view["kind"] != "question":
            decision = body.get("decision")
            if set(body) == {"decision"} and decision in self.view["decisions"]:
                return OUTCOMES[decision], {"decision": decision}
        else:
            answers = body.get("answers")
            questions = self.view["questions"]
            if set(body) == {"answers"} and isinstance(answers, list) and len(answers) == len(questions):
                raw = []
                for answer, q, source in zip(answers, questions, self.params["questions"]):
                    if not isinstance(answer, str):
                        break
                    option = next((i for i, o in enumerate(q["options"]) if o["id"] == answer), None)
                    if option is not None:
                        value = source["options"][option]
                        answer = value if isinstance(value, str) else value["label"]
                    elif not q["allow_text"]:
                        break
                    if (not answer.strip() or len(answer) > 4000
                            or any(unicodedata.category(c) == "Cs" for c in answer)):
                        break
                    raw.append(answer)
                else:
                    if self.rpc is None:
                        return "answered", "\n".join(raw)
                    return "answered", {"answers": {key: {"answers": [a]} for key, a in zip(self.keys, raw)}}
        raise HTTPException(422, "请选择可用的操作，或填写有效的回答。")

    def label(self):
        row = self.view
        return (row.get("inner_command") or row["command"] or next((f["path"] for f in row["files"]), None)
                or next((q["title"] for q in row["questions"]), None) or row["kind"])[:300]


def deny(method, rpc):
    if method in (COMMAND, FILE):
        return {"id": rpc, "result": {"decision": "decline"}}
    if method == QUESTION:
        return {"id": rpc, "result": {"answers": {}}}
    return {"id": rpc, "error": {"code": -32601, "message": "Unsupported request"}}
