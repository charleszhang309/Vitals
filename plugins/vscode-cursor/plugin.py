"""VS Code and Cursor workspace launch and default editor keyboard shortcuts."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unicodedata

from mac_agent import desktop_input
from mac_agent import keyboard_policy


PLATFORMS = {"win32": ("windows", "ctrl"), "darwin": ("macos", "cmd")}
SHORTCUTS = {
    "toggle-terminal": "ctrl+`",
    "toggle-sidebar": "{primary}+b",
    "command-palette": "{primary}+shift+p",
    "quick-open": "{primary}+p",
    "split-editor": "{primary}+\\",
    "run-task": "{primary}+shift+b",
    "format-document": "shift+alt+f",
    "global-search": "{primary}+shift+f",
    "toggle-comment": "{primary}+/",
}
# The shared keyboard vocabulary currently omits these three punctuation keys.
PUNCTUATION = {"`": (0xC0, 50), "\\": (0xDC, 42), "/": (0xBF, 44)}
EDITOR_APPS = {"code": ("Code.exe", "Microsoft VS Code", "Visual Studio Code.app"),
               "cursor": ("Cursor.exe", "cursor", "Cursor.app")}
_settings = {"editor": "code", "workspace_path": ""}


def configure(settings):
    global _settings
    _settings = {"editor": settings.get("editor", "code"), "workspace_path": settings.get("workspace_path", "")}


def _windows_punctuation(modifiers, code):
    class KeyInput(ctypes.Structure):
        _fields_ = [("virtual_key", wintypes.WORD), ("scan_code", wintypes.WORD), ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("extra_info", ctypes.c_size_t)]

    class MouseInput(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("mouse_data", wintypes.DWORD),
                    ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra_info", ctypes.c_size_t)]

    class InputValue(ctypes.Union):
        _fields_ = [("keyboard", KeyInput), ("mouse", MouseInput)]

    class Input(ctypes.Structure):
        _fields_ = [("kind", wintypes.DWORD), ("value", InputValue)]

    keys = [desktop_input.WIN_MOD[modifier] for modifier in modifiers] + [code]
    events = [Input(1, InputValue(keyboard=KeyInput(key, 0, 0, 0, 0))) for key in keys]
    events.extend(Input(1, InputValue(keyboard=KeyInput(key, 0, 2, 0, 0))) for key in reversed(keys))
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    if not user32.GetForegroundWindow():
        raise RuntimeError("Interactive desktop unavailable")
    send = user32.SendInput
    send.argtypes = [wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int]
    send.restype = wintypes.UINT
    if send(len(events), (Input * len(events))(*events), ctypes.sizeof(Input)) != len(events):
        raise RuntimeError("Windows declined keyboard input")


def _send_shortcut(platform, shortcut):
    *modifiers, key = shortcut.split("+")
    if key not in PUNCTUATION:
        desktop_input.dispatch_input(platform, shortcut=shortcut)
        return
    win_code, mac_code = PUNCTUATION[key]
    # Keep the same lock, local consent and audit as Vitals' normal keyboard dispatcher.
    with desktop_input.INPUT_LOCK:
        if platform == "windows":
            _windows_punctuation(modifiers, win_code)
        else:
            keyboard_policy.require_enabled()
            keyboard_policy.audit("local", "hub", {"hotkey": shortcut})
            flags = sum(desktop_input.MAC_MOD[modifier] for modifier in modifiers)
            desktop_input.mac_input([], None, None, symbolic_binding=(mac_code, flags))


def _valid_workspace(raw):
    if not isinstance(raw, str) or not raw or len(raw) > 500 or any(
        unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in raw
    ):
        raise ValueError("Invalid workspace path")
    directory = Path(raw).expanduser()
    if not directory.is_absolute():
        raise ValueError("An absolute workspace path is required")
    if os.name == "nt":
        _require_local_drive(directory)
    directory = directory.resolve(strict=True)
    if os.name == "nt":
        _require_local_drive(directory)
    if not directory.is_dir():
        raise ValueError("Workspace directory does not exist")
    return directory


def _require_local_drive(directory):
    if not re.fullmatch(r"[A-Za-z]:\\", directory.anchor):
        raise ValueError("A local workspace drive is required")
    get_type = ctypes.windll.kernel32.GetDriveTypeW
    get_type.argtypes = [wintypes.LPCWSTR]
    get_type.restype = wintypes.UINT
    if get_type(directory.anchor) not in {2, 3, 5, 6}:  # removable, fixed, optical, RAM disk
        raise ValueError("A local workspace drive is required")


def _windows_cli(editor):
    executable, install_name, _ = EDITOR_APPS[editor]
    roots = []
    if wrapper := shutil.which(f"{editor}.cmd"):
        roots.append(Path(wrapper).resolve().parent.parent)
    if binary := shutil.which(executable):
        roots.append(Path(binary).resolve().parent)
    if local := os.environ.get("LOCALAPPDATA"):
        roots.append(Path(local) / "Programs" / install_name)
    for name in ("ProgramFiles", "ProgramFiles(x86)"):
        if base := os.environ.get(name):
            roots.append(Path(base) / install_name)

    for root in roots:
        binary = root / executable
        cli = root / "resources" / "app" / "out" / "cli.js"
        if not binary.is_file():
            continue
        if cli.is_file():
            return [str(binary), str(cli)]
        # Recent Windows distributions may put resources in a versioned subdirectory.
        wrapper = root / "bin" / f"{editor}.cmd"
        try:
            with wrapper.open(encoding="utf-8", errors="replace") as stream:
                version = re.search(r"\\([0-9a-f]{7,40})\\resources\\app\\out\\cli\.js", stream.read(4096), re.I)
        except OSError:
            continue
        if version:
            cli = root / version.group(1) / "resources" / "app" / "out" / "cli.js"
            if cli.is_file():
                return [str(binary), str(cli)]
    raise FileNotFoundError("Editor CLI unavailable")


def _mac_cli(editor):
    if binary := shutil.which(editor):
        return [str(Path(binary).resolve())]
    app = EDITOR_APPS[editor][2]
    for applications in (Path("/Applications"), Path.home() / "Applications"):
        binary = applications / app / "Contents" / "Resources" / "app" / "bin" / editor
        if binary.is_file():
            return [str(binary)]
    raise FileNotFoundError("Editor CLI unavailable")


def _open_workspace(platform, params):
    try:
        directory = _valid_workspace(params.get("path") or _settings["workspace_path"])
    except (OSError, RuntimeError, ValueError):
        return {"ok": False, "message": "请选择有效的本地文件夹。 / Choose an existing local folder."}

    try:
        editor = _settings["editor"]
        options = {}
        if platform == "windows":
            args = _windows_cli(editor)
            # Invoke the application's CLI entry point directly. A .cmd wrapper can invoke cmd.exe
            # even with shell=False, and the GUI executable alone may wait until the editor closes.
            env = os.environ.copy()
            for key in ("VSCODE_DEV", "VSCODE_IPC_HOOK_CLI", "NODE_OPTIONS"):
                env.pop(key, None)
            env["ELECTRON_RUN_AS_NODE"] = "1"
            options = {"env": env, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        else:
            args = _mac_cli(editor)
        subprocess.run([*args, str(directory)], shell=False, timeout=10, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "message": "无法打开工作区，请检查编辑器 CLI。 / Unable to open workspace. Check the editor CLI."}
    return {"ok": True}


def execute_action(action_id, params):
    if sys.platform not in PLATFORMS:
        return {"ok": False, "message": "仅支持 Windows 和 macOS。 / Supported on Windows and macOS."}
    platform, primary = PLATFORMS[sys.platform]
    if action_id == "open-workspace":
        return _open_workspace(platform, params)
    try:
        _send_shortcut(platform, SHORTCUTS[action_id].format(primary=primary))
    except (OSError, RuntimeError, ValueError):
        return {"ok": False, "message": "无法发送快捷键，请检查桌面与键盘权限。 / Check the desktop and keyboard permissions."}
    return {"ok": True}
