import json
import os
from pathlib import Path
from shutil import which
import subprocess
import sys
from time import monotonic

import pytest

from mac_agent import claude_hook, claude_hooks
from mac_agent.ai_tasks import HOOK_EVENTS


COMMAND = '"/synthetic/Vitals Agent" --claude-hook'
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def isolate_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))


def test_command_quotes_and_dev_entry(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    quoted = claude_hooks.hook_command('/synthetic/Vitals $Agent')
    assert quoted == '"/synthetic/Vitals \\$Agent" --claude-hook'
    dev = claude_hooks.hook_command()
    assert " -m mac_agent.claude_hook --claude-hook" in dev
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert claude_hooks.hook_command().endswith('" --claude-hook')


@pytest.mark.parametrize("shell", ["powershell", "bash"])
def test_windows_hook_command_parses_in_both_shells(shell, monkeypatch, tmp_path):
    if shell == "powershell":
        program = which("pwsh") or which("powershell")
        system = Path(os.environ.get("SystemRoot", "C:/Windows"))
        fallback = system / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    else:
        program = which("bash")
        fallback = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git" / "bin" / "bash.exe"
    program = program or (str(fallback) if fallback.is_file() else None)
    if program is None:
        pytest.skip(f"{shell} unavailable")
    windows = sys.platform == "win32"
    monkeypatch.setattr(sys, "platform", "win32")
    command = claude_hooks.hook_command(r"C:\Program Files\Vitals user's $bin\vitals.exe")
    assert claude_hooks._options(command)["shell"] == "powershell"
    if shell == "powershell":
        script = ("$tokens = $parseErrors = $null; "
                  "[System.Management.Automation.Language.Parser]::ParseInput("
                  "$env:VITALS_TEST_HOOK, [ref]$tokens, [ref]$parseErrors) > $null; "
                  "if ($parseErrors.Count) { $parseErrors; exit 1 }")
        result = subprocess.run([program, "-NoProfile", "-Command", script],
                                env={**os.environ, "VITALS_TEST_HOOK": command}, capture_output=True, timeout=8)
    else:
        result = subprocess.run([program, "-n"], input=command.encode(), capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr
    if windows:
        env = hook_env(tmp_path)
        env["PATH"] = str(system_powershell_dir()) + os.pathsep + env.get("PATH", "")
        result = subprocess.run(
            [program, "-NoProfile", "-Command", claude_hooks.hook_command()] if shell == "powershell"
            else [program, "-c", claude_hooks.hook_command()],
            input=b'{"hook_event_name":"Stop","session_id":"windows-test"}',
            env=env, capture_output=True, timeout=8,
        )
        assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
        assert json.loads(hook_path(tmp_path).read_bytes())["session_id"] == "windows-test"


def system_powershell_dir():
    return Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32" / "WindowsPowerShell" / "v1.0"


OPTIONS = {"async": True, "timeout": 5, "onFailure": "continue"}


def test_install_remove_and_backup_preserve_user_hooks(tmp_path):
    path = tmp_path / "settings.json"
    backups = tmp_path / "backup"
    user_commands = [
        {"matcher": "foo", "hooks": [{"type": "command", "command": "older hook"}]},
        {"hooks": [{"type": "command", "command": COMMAND + " different"}]},
        {"hooks": [{"type": "prompt", "prompt": "synthetic prompt"}]},
    ]
    initial = {"permissions": {"allow": ["Read"]},
               "hooks": {"Stop": user_commands, "SessionStart": [{"hooks": [{"type": "command", "command": "custom"}]}]}}
    original = json.dumps(initial).encode()
    path.write_bytes(original)
    assert claude_hooks.status(path, COMMAND) == {"installed": False, "error": None}
    assert claude_hooks.install(path, COMMAND, backups) == {"installed": True, "error": None}
    saved, = backups.iterdir()
    assert saved.name.startswith("settings-") and saved.read_bytes() == original
    if os.name != "nt":
        assert saved.stat().st_mode & 0o777 == 0o600
    data = json.loads(path.read_bytes())
    assert data["hooks"]["Stop"][:-1] == user_commands
    assert data["hooks"]["SessionStart"] == initial["hooks"]["SessionStart"]
    for event in HOOK_EVENTS:
        assert data["hooks"][event][-1] == {"hooks": [{"type": "command", "command": COMMAND, **OPTIONS}]}
    before = path.stat().st_mtime_ns
    assert claude_hooks.status(path, COMMAND) == claude_hooks.install(path, COMMAND, backups)
    assert path.stat().st_mtime_ns == before and list(backups.iterdir()) == [saved]
    removed = path.read_bytes()
    assert claude_hooks.remove(path, COMMAND, backups) == {"installed": False, "error": None}
    assert removed in [backup.read_bytes() for backup in backups.iterdir()]
    assert json.loads(path.read_bytes()) == initial
    before = path.stat().st_mtime_ns
    assert claude_hooks.remove(path, COMMAND) == {"installed": False, "error": None}
    assert path.stat().st_mtime_ns == before


def test_install_missing_default_settings(tmp_path):
    path = tmp_path / "claude" / "settings.json"
    assert claude_hooks.install(command=COMMAND)["installed"]
    config = json.loads(path.read_bytes())
    for event in HOOK_EVENTS:
        hook, = config["hooks"][event][0]["hooks"]
        assert hook == {"type": "command", "command": COMMAND, **OPTIONS}


def test_install_only_appends_missing_events_and_remove_preserves_mixed_groups(tmp_path):
    path = tmp_path / "settings.json"
    owned = {"type": "command", "command": COMMAND}
    user = {"type": "command", "command": "user hook"}
    path.write_text(json.dumps({"hooks": {"Stop": [{"matcher": "foo", "hooks": [user, owned, user]}]}}))
    assert claude_hooks.install(path, COMMAND, tmp_path / "backup")["installed"]
    assert json.loads(path.read_bytes())["hooks"]["Stop"] == [{"matcher": "foo", "hooks": [user, {**owned, **OPTIONS}, user]}]
    assert not claude_hooks.remove(path, COMMAND)["installed"]
    assert json.loads(path.read_bytes()) == {"hooks": {"Stop": [{"matcher": "foo", "hooks": [user, user]}]}}


def test_windows_reinstall_replaces_the_legacy_command_in_place(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Program Files\Vitals\vitals.exe")
    path = tmp_path / "settings.json"
    old = claude_hooks._shell_command(None)
    path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": old, "timeout": 5},
        {"type": "command", "command": old + " --elsewhere"},
    ]}]}}))
    assert claude_hooks.status(path, details=True) == {"installed": True, "current": False, "error": None}
    assert claude_hooks.install(path, backup_dir=tmp_path / "backups")["installed"]
    installed, user = json.loads(path.read_bytes())["hooks"]["Stop"][0]["hooks"]
    assert installed == {"type": "command", "command": claude_hooks.hook_command(), "shell": "powershell", **OPTIONS}
    assert user["command"] == old + " --elsewhere"
    assert claude_hooks.status(path, details=True) == {"installed": True, "current": True, "error": None}


@pytest.mark.parametrize("operation", ["install", "remove"])
@pytest.mark.parametrize("keep_editing", [False, True])
def test_concurrent_edit_survives(tmp_path, monkeypatch, operation, keep_editing):
    path, backups = tmp_path / "settings.json", tmp_path / "backups"
    path.write_text('{"actor": "initial"}')
    if operation == "remove":
        assert claude_hooks.install(path, COMMAND, backups)["installed"]
    real_read = claude_hooks._read
    calls = 0
    original_times = path.stat()
    concurrent = b""

    def read(file):
        nonlocal calls, concurrent
        calls += 1
        if calls == 2 or keep_editing and calls in (4, 6):
            contents = path.read_bytes()
            marker = b"initial" if calls == 2 else f"edit-{calls - 2:02}".encode()
            concurrent = contents.replace(marker, f"edit-{calls:02}".encode())
            assert concurrent != contents and len(concurrent) == len(contents)
            path.write_bytes(concurrent)
            os.utime(path, ns=(original_times.st_atime_ns, original_times.st_mtime_ns))
        return real_read(file)

    monkeypatch.setattr(claude_hooks, "_read", read)
    if operation == "install":
        result = claude_hooks.install(path, COMMAND, backups)
    else:
        result = claude_hooks.remove(path, COMMAND)
    if keep_editing:
        assert result == {"error": "settings_changed", "installed": operation == "remove"}
        assert path.read_bytes() == concurrent
    else:
        assert result == {"error": None, "installed": operation == "install"}
        assert json.loads(path.read_bytes())["actor"] == "edit-02"


def test_backup_rotation_keeps_five_and_leaves_user_backup(tmp_path):
    path, backups = tmp_path / "settings.json", tmp_path / "backups"
    backups.mkdir()
    user_backup = backups / "settings-manual.json"
    user_backup.write_text("{}")
    for _ in range(4):
        assert claude_hooks.install(path, COMMAND, backups)["installed"]
        assert not claude_hooks.remove(path, COMMAND, backups)["installed"]
    assert user_backup.exists()
    assert len(list(backups.iterdir())) == 6


def test_invalid_settings_stay_intact_and_report_generic_error(tmp_path):
    path = tmp_path / "settings.json"
    path.write_bytes(b'{broken synthetic secret')
    result = claude_hooks.install(path, COMMAND, tmp_path / "backups")
    assert result == {"installed": False, "error": "settings_invalid"}
    assert path.read_bytes() == b'{broken synthetic secret'


def hook_env(tmp_path):
    return {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "LOCALAPPDATA": str(tmp_path)}


def hook_path(tmp_path):
    root = tmp_path if sys.platform == "win32" else tmp_path / "Library" / "Application Support"
    return root / "Vitals" / "claude-hook-events.jsonl"


@pytest.mark.parametrize("args", [["-m", "mac_agent.claude_hook"],
                                 ["desktop/scripts/sidecar_entry.py", "--claude-hook"],
                                 ["mac_agent/agent.py", "--claude-hook"]])
def test_hook_entry_allowlist_and_silent_bad_input(tmp_path, args):
    payload = {"hook_event_name": "PermissionRequest", "session_id": "test-session",
               "cwd": "C:\\synthetic\\sensitive\\project", "notification_type": "permission_prompt",
               "tool_name": "Bash", "prompt": "synthetic prompt", "transcript_path": "/synthetic/private",
               "tool_input": {"command": "hidden command"}, "last_assistant_message": "synthetic reply"}
    path = hook_path(tmp_path)
    for raw in (b"{invalid", json.dumps(payload).encode()):
        reply = subprocess.run([sys.executable, *args], input=raw, capture_output=True,
                               cwd=ROOT, env=hook_env(tmp_path), timeout=3)
        assert (reply.returncode, reply.stdout, reply.stderr) == (0, b"", b"")
    record = json.loads(path.read_bytes())
    assert isinstance(record.pop("ts"), float)
    assert record == {"event": "PermissionRequest", "session_id": "test-session", "cwd": "project",
                      "notification_type": "permission_prompt", "tool_name": "Bash"}


def test_hook_rotates_and_exits_with_open_stdin(tmp_path):
    path = hook_path(tmp_path)
    path.parent.mkdir(parents=True)
    contents = b" " * claude_hook._ROTATE_BYTES
    path.write_bytes(contents)
    args = [sys.executable, "-m", "mac_agent.claude_hook"]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          cwd=ROOT, env=hook_env(tmp_path)) as proc:
        # Leave stdin open. A blocked read must not keep the hook process alive.
        assert proc.wait(timeout=2) == 0
        assert proc.stdout.read() == proc.stderr.read() == b""
    assert path.read_bytes() == contents
    result = subprocess.run(args, input=b'{"hook_event_name":"Stop","session_id":"one"}',
                            capture_output=True, cwd=ROOT, env=hook_env(tmp_path), timeout=3)
    assert result.returncode == 0 and json.loads(path.read_bytes())["event"] == "Stop"
    assert path.with_suffix(".jsonl.1").read_bytes() == contents


def test_failed_rotation_appends_to_current_log(tmp_path, monkeypatch):
    path = tmp_path / "hooks.jsonl"
    path.write_bytes(b"1234")
    monkeypatch.setattr(claude_hook, "_ROTATE_BYTES", 4)

    def blocked(*args):
        raise PermissionError

    monkeypatch.setattr(claude_hook.os, "replace", blocked)
    claude_hook._append(path, b"event\n", monotonic() + 1)
    assert path.read_bytes() == b"1234event\n"
