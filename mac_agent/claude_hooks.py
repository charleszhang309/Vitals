"""Manage the exact Vitals commands in Claude Code's user hook settings."""

from base64 import b64encode
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from mac_agent.ai_tasks import HOOK_EVENTS, _claude_home, default_hook_events_path


_BACKUP_NAME = re.compile(r"settings-\d{8}T\d{6}\.\d{6}Z-\w+\.json")


def _shell_command(executable):
    def quote(value):
        if sys.platform == "win32":
            value = value.replace("\\", "/")
        return '"' + re.sub(r'[\\"$`]', lambda match: "\\" + match[0], value) + '"'

    if executable is not None or getattr(sys, "frozen", False):
        return f"{quote(executable or sys.executable)} --claude-hook"
    root = str(Path(__file__).resolve().parent.parent)
    return f"cd {quote(root)} && {quote(sys.executable)} -m mac_agent.claude_hook --claude-hook"


def hook_command(executable: str | None = None) -> str:
    if sys.platform != "win32":
        return _shell_command(executable)

    def quote(value):
        return "'" + value.replace("'", "''") + "'"

    script = f"& {quote(executable or sys.executable)}"
    if executable is None and not getattr(sys, "frozen", False):
        root = quote(str(Path(__file__).resolve().parent.parent))
        script = f"Set-Location -LiteralPath {root} -ErrorAction Stop\n{script} -m mac_agent.claude_hook"
    # The launcher also works when older releases ignore the per-hook shell.
    script = f"$ProgressPreference = 'SilentlyContinue'\ntry {{ {script} --claude-hook *> $null }} catch {{}}\nexit 0"
    encoded = b64encode(script.encode("utf-16-le")).decode("ascii")
    return f"powershell.exe -NoProfile -NonInteractive -EncodedCommand {encoded} # --claude-hook"


def _options(command):
    fields = {"async": True, "timeout": 5, "onFailure": "continue"}
    if command.startswith("powershell.exe ") and sys.platform == "win32":
        fields["shell"] = "powershell"
    return fields


def _commands_to_match(command):
    if command is not None:
        return (command,)
    return hook_command(), _shell_command(None)


def _result(installed=False, error=None):
    return {"installed": installed, "error": error}


def _path(settings_path):
    return (settings_path if settings_path is not None else _claude_home() / "settings.json").resolve()


def _read(path):
    try:
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            contents = stream.read()
            after = path.stat()
    except FileNotFoundError:
        return None, None

    def signature(info):
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size

    if signature(before) != signature(after) or len(contents) != after.st_size:
        raise _SettingsChanged
    return signature(after), contents


class _SettingsChanged(Exception):
    pass


def _document(contents):
    settings = {} if contents is None else json.loads(contents.decode("utf-8-sig"))
    if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
        raise ValueError
    hooks = settings.get("hooks", {})
    if any(not isinstance(hooks.get(event, []), list) for event in HOOK_EVENTS):
        raise ValueError
    return settings, hooks


def _owned(hook, commands):
    return (isinstance(hook, dict) and hook.get("type") == "command"
            and hook.get("command") in commands)


def _members(group):
    return group["hooks"] if isinstance(group, dict) and isinstance(group.get("hooks"), list) else ()


def _owned_events(hooks, commands):
    found = {}
    for event in HOOK_EVENTS:
        owned = [hook for group in hooks.get(event, []) for hook in _members(group) if _owned(hook, commands)]
        if owned:
            found[event] = owned
    return found


def status(settings_path: Path | None = None, command: str | None = None, *, details=False) -> dict:
    commands = _commands_to_match(command)
    try:
        _, contents = _read(_path(settings_path))
        _, hooks = _document(contents)
        owned = _owned_events(hooks, commands)
        result = _result(bool(owned))
        if details:
            expected = {"command": commands[0], **_options(commands[0])}
            result["current"] = len(owned) == len(HOOK_EVENTS) and all(
                type(hook.get("async")) is bool and all(hook.get(key) == value for key, value in expected.items())
                for entries in owned.values() for hook in entries)
        return result
    except _SettingsChanged:
        return _result(error="settings_changed")
    except (ValueError, RecursionError):
        return _result(error="settings_invalid")
    except (OSError, RuntimeError):
        return _result(error="settings_unreadable")


def _backup(contents, directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    with tempfile.NamedTemporaryFile(dir=directory, prefix=f"settings-{stamp}-", suffix=".json",
                                     delete=False) as file:
        file.write(contents if contents is not None else b"{}\n")
        file.flush()
        os.fsync(file.fileno())
    backups = sorted(path for path in directory.iterdir() if _BACKUP_NAME.fullmatch(path.name))
    for path in backups[:-5]:
        path.unlink(missing_ok=True)


def _write(path, settings, original, directory):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(settings, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        _backup(original[1], directory)
        if _read(path) != original:
            raise _SettingsChanged
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _remove_owned(hooks, commands, existing):
    for event in existing:
        remaining_groups = []
        for group in hooks[event]:
            members = _members(group)
            kept = [hook for hook in members if not _owned(hook, commands)]
            if len(kept) == len(members):
                remaining_groups.append(group)
            elif kept or group.keys() - {"matcher", "hooks"}:
                remaining_groups.append({**group, "hooks": kept})
        if remaining_groups:
            hooks[event] = remaining_groups
        else:
            del hooks[event]


def _update(settings_path, command, backup_dir, *, installing):
    commands = _commands_to_match(command)
    if "--claude-hook" not in commands[0]:
        return _result(error="write_failed")
    try:
        path = _path(settings_path)
        directory = backup_dir or default_hook_events_path().parent / "claude-hook-backups"
        for _ in range(3):
            try:
                original = _read(path)
            except _SettingsChanged:
                continue
            except OSError:
                return _result(error="settings_unreadable")
            try:
                settings, hooks = _document(original[1])
            except (ValueError, RecursionError):
                return _result(error="settings_invalid")
            existing = _owned_events(hooks, commands)
            changed = bool(existing)
            if installing:
                changed = False
                options = {"type": "command", "command": commands[0], **_options(commands[0])}
                settings["hooks"] = hooks
                for event in HOOK_EVENTS:
                    if event not in existing:
                        hooks.setdefault(event, []).append({"hooks": [options.copy()]})
                        changed = True
                    for hook in existing.get(event, ()):
                        if any(hook.get(key) != value for key, value in options.items()) or hook.get("async") is not True:
                            hook.update(options)
                            changed = True
            elif existing:
                _remove_owned(hooks, commands, existing)
                if not hooks:
                    settings.pop("hooks", None)
            if not changed:
                return _result(installing)
            try:
                _write(path, settings, original, directory)
            except _SettingsChanged:
                continue
            return _result(installing)
        error = "settings_changed"
    except (OSError, RuntimeError, ValueError):
        error = "write_failed"
    return {**status(settings_path, command), "error": error}


def install(settings_path: Path | None = None, command: str | None = None, backup_dir: Path | None = None) -> dict:
    return _update(settings_path, command, backup_dir, installing=True)


def remove(settings_path: Path | None = None, command: str | None = None, backup_dir: Path | None = None) -> dict:
    return _update(settings_path, command, backup_dir, installing=False)


class HookReconciler:
    """Retry settings changes using the caller's existing lifecycle."""

    def __init__(self):
        self.desired = None
        self.result = _result()
        self.retry_at = None
        self.failures = 0

    def reconcile(self, desired, now):
        if desired != self.desired:
            self.desired, self.retry_at, self.failures = desired, None, 0
        if self.retry_at is not None and now < self.retry_at:
            return self.result
        observed = status(details=True)
        current = observed.pop("current", False)
        if not observed["error"] and (desired and not current or not desired and observed["installed"]):
            observed = install() if desired else remove()
        if observed["error"]:
            self.retry_at = now + (60, 300, 900)[min(self.failures, 2)]
            self.failures += 1
        else:
            self.retry_at, self.failures = None, 0
        self.result = observed
        return observed
