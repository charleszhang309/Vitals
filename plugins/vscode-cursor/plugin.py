"""VS Code and Cursor workspace launch and default editor keyboard shortcuts."""

import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys

from backend.deck_plugin_targets import workspace_path as _valid_workspace
from mac_agent import desktop_input
from mac_agent.native import javascript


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
EDITOR_APPS = {
    "code": ("Code.exe", "Microsoft VS Code", "Visual Studio Code.app", "com.microsoft.VSCode", "VS Code"),
    "code-insiders": ("Code - Insiders.exe", "Microsoft VS Code Insiders", "Visual Studio Code - Insiders.app",
                      "com.microsoft.VSCodeInsiders", "VS Code Insiders"),
    # https://forum.cursor.com/t/cursor-bundle-identifier/779
    "cursor": ("Cursor.exe", "cursor", "Cursor.app", "com.todesktop.230313mzl4w4u92", "Cursor"),
}
_settings = {"editor": "code", "workspace_path": ""}


def configure(settings):
    global _settings
    _settings = {"editor": settings.get("editor", "code"), "workspace_path": settings.get("workspace_path", "")}


def _windows_cli(editor):
    executable, install_name = EDITOR_APPS[editor][:2]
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


MAC_APP = """
function run(args) {
    ObjC.import("AppKit");
    const url = $.NSWorkspace.sharedWorkspace.URLForApplicationWithBundleIdentifier(args[0]);
    return url.isNil() ? "" : ObjC.unwrap(url.path);
}
"""


def _mac_cli(editor):
    app, bundle = EDITOR_APPS[editor][2:4]
    relative = Path("Contents/Resources/app/bin") / ("code" if editor == "code-insiders" else editor)
    candidates = []
    try:
        location = javascript(MAC_APP, bundle, timeout=2).rstrip("\r\n")
        if Path(location).is_absolute():
            candidates.append(Path(location) / relative)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        pass
    if binary := shutil.which(editor):
        candidates.append(Path(binary))
    candidates.extend(directory / app / relative for directory in (Path("/Applications"), Path.home() / "Applications"))
    for candidate in candidates:
        try:
            cli = candidate.resolve(strict=True)
            if not cli.is_file() or cli.parts[-len(relative.parts):] != relative.parts:
                continue
            root = cli.parents[len(relative.parts) - 1]
            if root.suffix.lower() != ".app":
                continue
            with (root / "Contents/Info.plist").open("rb") as stream:
                info = plistlib.load(stream)
                if isinstance(info, dict) and info.get("CFBundleIdentifier") == bundle:
                    return [str(cli)]
        except (OSError, RuntimeError, ValueError, plistlib.InvalidFileException):
            continue
    raise FileNotFoundError("Editor CLI unavailable")


def _open_workspace(platform, params):
    try:
        directory = _valid_workspace(params.get("path") or _settings["workspace_path"])
    except (ImportError, OSError, RuntimeError, ValueError):
        return {"ok": False, "message": "请选择有效的本地文件夹。 / Choose an existing local folder."}

    try:
        editor = _settings["editor"]
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("VSCODE_", "CURSOR_")) and key not in {"NODE_OPTIONS", "ELECTRON_RUN_AS_NODE"}}
        options = {"env": env}
        if platform == "windows":
            args = _windows_cli(editor)
            # Invoke the application's CLI entry point directly. A .cmd wrapper can invoke cmd.exe
            # even with shell=False, and the GUI executable alone may wait until the editor closes.
            env["ELECTRON_RUN_AS_NODE"] = "1"
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if os.getenv("VITALS_DESKTOP_JOB") == "1":
                # Never retry without breakaway: the desktop job kills its members on exit.
                flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
            options["creationflags"] = flags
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
        image, _, _, bundle, name = EDITOR_APPS[_settings["editor"]]
        desktop_input.dispatch_input(platform, shortcut=SHORTCUTS[action_id].format(primary=primary),
                                     foreground=image if platform == "windows" else bundle)
    except desktop_input.ForegroundMismatch:
        return {"ok": False, "message": f"请先切换到 {name}"}
    except (OSError, RuntimeError, ValueError):
        return {"ok": False, "message": "无法发送快捷键，请检查桌面与键盘权限。 / Check the desktop and keyboard permissions."}
    return {"ok": True}
