"""Interactive Windows system controls. Native handles stay on the calling thread."""

from collections import defaultdict
import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from uuid import UUID

from fastapi import HTTPException
import psutil

from .audio_windows import ENDPOINT_ERRORS, run_audio


_PERSONALIZE = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
_THEME_VALUES = ("AppsUseLightTheme", "SystemUsesLightTheme")
_THEME_LOCK = Lock()
SESSION_MANAGER_RETRY = 10
_FOLDER_IDS = {
    "desktop": "b4bfcc3a-db2c-424c-b029-7fe99a87c641",
    "downloads": "374de290-123f-4565-9164-39c4925e467b",
    "documents": "fdd39ad0-238f-46af-adb4-6c85480369c7",
    "pictures": "33e28130-4e1e-4676-835a-98395c3bc3bb",
    "music": "4bd8d571-6d19-48d3-be97-422220080e43",
    "videos": "18989b1d-99b5-455b-841c-ab7c74e4ddfc",
}


def known_folder(folder):
    if folder == "home":
        return Path.home()
    folder_id = (ct.c_ubyte * 16).from_buffer_copy(UUID(_FOLDER_IDS[folder]).bytes_le)
    buf = ct.c_void_p()
    shell = ct.WinDLL("shell32")
    shell.SHGetKnownFolderPath.argtypes = [ct.c_void_p, wt.DWORD, wt.HANDLE, ct.POINTER(ct.c_void_p)]
    result = shell.SHGetKnownFolderPath(ct.byref(folder_id), 0, None, ct.byref(buf))
    try:
        if result != 0 or not buf.value:
            raise OSError("known folder unavailable")
        return Path(ct.wstring_at(buf))
    finally:
        ct.windll.ole32.CoTaskMemFree(buf)


def resolve_folder(folder, folders):
    try:
        if folder.startswith("custom:"):
            path = (folders or {}).get(folder.removeprefix("custom:"))
            if path is None:
                raise HTTPException(404, "找不到该文件夹")
            directory = Path(path)
        else:
            directory = known_folder(folder)
        if not directory.is_absolute() or not directory.is_dir():
            raise NotADirectoryError
        return directory
    except OSError:
        raise HTTPException(404, "文件夹不可用") from None


def open_folder(folder, folders):
    directory = resolve_folder(folder, folders)
    try:
        os.startfile(str(directory))
    except OSError:
        raise HTTPException(404, "文件夹不可用") from None


def _theme_value(registry, key, name):
    try:
        return registry.QueryValueEx(key, name)[0]
    except FileNotFoundError:
        return 1


def appearance(mode=None):
    import winreg

    access = winreg.KEY_QUERY_VALUE | (winreg.KEY_SET_VALUE if mode else 0)
    with _THEME_LOCK, winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PERSONALIZE, 0, access) as key:
        old = [_theme_value(winreg, key, name) for name in _THEME_VALUES]
        if mode is None:
            return "light" if old[0] else "dark"
        light = int(not old[0]) if mode == "toggle" else int(mode == "light")
        winreg.SetValueEx(key, _THEME_VALUES[0], 0, winreg.REG_DWORD, light)
        try:
            winreg.SetValueEx(key, _THEME_VALUES[1], 0, winreg.REG_DWORD, light)
        except OSError:
            winreg.SetValueEx(key, _THEME_VALUES[0], 0, winreg.REG_DWORD, old[0])
            raise
        broadcast = ct.windll.user32.SendMessageTimeoutW
        broadcast.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPCWSTR, wt.UINT, wt.UINT, ct.c_void_p]
        broadcast(0xFFFF, 0x001A, 0, "ImmersiveColorSet", 0x0002, 100, None)
        return "light" if light else "dark"


def appearance_writable():
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PERSONALIZE, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE):
        return True


def desktop_available():
    user = ct.windll.user32
    user.GetShellWindow.restype = wt.HWND
    return bool(user.GetShellWindow())


def topmost():
    user = ct.WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = wt.HWND
    user.GetShellWindow.restype = wt.HWND
    window = user.GetForegroundWindow()
    if not window or window == user.GetShellWindow():
        raise HTTPException(409, "没有可置顶的前台窗口")
    user.GetWindowLongW.argtypes = [wt.HWND, ct.c_int]
    style = user.GetWindowLongW(window, -20)  # GWL_EXSTYLE
    enabled = not bool(style & 0x00000008)  # WS_EX_TOPMOST
    user.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT]
    if not user.SetWindowPos(window, -1 if enabled else -2, 0, 0, 0, 0, 0x13):
        raise HTTPException(409, "无法更改当前窗口的置顶状态")
    return enabled


def _group_sessions(sessions, app=None, *, percent=None, muted=None, step=None, toggle=False,
                    individual=False, stream=None, expected=None, errors=()):
    groups = defaultdict(list)
    for session in sessions:
        try:
            process = session.Process
            if process is None or session.State not in (0, 1):
                continue
            key = process.name().lower()
            if (app is not None and key != app) or not re.fullmatch(r'[^/\\<>:"|?*\x00-\x1f]{1,251}\.exe', key):
                continue
            instance = session.InstanceIdentifier if individual or stream is not None else None
            if stream is not None and stream != instance:
                continue
            volume = session.SimpleAudioVolume
            label = session.DisplayName
            if not label or label.startswith("@") or "\\" in label or "/" in label:
                label = key[:-4]
            groups[key].append((volume, {"app": key, "name": label[:256], "active": session.State == 1,
                                        **({"stream": instance} if individual else {}),
                                        "percent": round(100 * volume.GetMasterVolume()),
                                        "muted": bool(volume.GetMute())}))
        except errors:
            continue  # Sessions routinely disappear during enumeration.
    if app is None:
        return {"sessions": [_summary(groups[key]) for key in sorted(groups)]}
    group = groups.get(app)
    if not group:
        if stream is not None:
            return None
        raise HTTPException(409, "该应用当前没有播放音频")
    if individual:
        return [row for _, row in group]
    current = _summary(group)
    if step is not None:
        percent = min(100, max(0, current["percent"] + step))
    if toggle:
        muted = not current["muted"]
    for volume, row in group:
        if percent is not None:
            if expected is not None and round(100 * volume.GetMasterVolume()) != expected:
                return None
            volume.SetMasterVolume(percent / 100, None)
            row["percent"] = round(100 * volume.GetMasterVolume())
        if muted is not None:
            if expected is not None and bool(volume.GetMute()) != expected:
                return None
            volume.SetMute(int(muted), None)
            row["muted"] = bool(volume.GetMute())
    return _summary(group)


def _summary(group):
    # Windows can assign separate streams to the same executable. Report a
    # deterministic active representative and mute all streams as one app.
    rows = [row for volume, row in group]
    primary = max(rows, key=lambda row: (row["active"], row["percent"], row["name"]))
    return {**primary, "muted": all(row["muted"] for row in rows)}


def _sessions(cache, app, changes):
    from pycaw.api.audiopolicy import IAudioSessionControl2
    from pycaw.utils import AudioSession

    for attempt in range(2):
        sessions, reachable = [], False
        try:
            snapshot = cache.endpoints(cache.render, refresh=bool(attempt))
            for key, (_, device) in snapshot.devices.items():
                if monotonic() < snapshot.session_retry_after.get(key, 0):
                    continue
                try:
                    enumerator = device.AudioSessionManager.GetSessionEnumerator()
                    count = enumerator.GetCount()
                except ENDPOINT_ERRORS:
                    if attempt == 0:
                        raise
                    snapshot.session_retry_after[key] = monotonic() + SESSION_MANAGER_RETRY
                    continue
                reachable = True
                for i in range(count):
                    try:
                        control = enumerator.GetSession(i)
                        if control:
                            sessions.append(AudioSession(control.QueryInterface(IAudioSessionControl2)))
                    except ENDPOINT_ERRORS:
                        continue  # A live session can disappear after GetCount().
        except ENDPOINT_ERRORS:
            if attempt == 0:
                continue
            raise
        break
    if not reachable:
        raise HTTPException(409, "该设备不支持分应用音量")
    return _group_sessions(sessions, app, **changes, errors=(*ENDPOINT_ERRORS, psutil.Error))


def app_audio(app=None, **changes):
    return run_audio(_sessions, app, changes)
