"""Allowlisted Start Menu inventory and read-only Windows peripheral telemetry."""

import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
import ntpath
import os
from pathlib import Path
import subprocess
from threading import Lock

import psutil


START_MENU = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$apps = @(Get-StartApps | ForEach-Object { @{id=$_.AppID; name=$_.Name} })
# Packaged apps often have no shortcut. Resolve only manifest-declared executables.
$packaged = @{}
$families = @{}
foreach ($item in $apps) {
    if ($item.id -like '*!*') {
        $packaged[$item.id] = $item
        $families[($item.id -split '!', 2)[0]] = $true
    }
}
if ($packaged.Count -and (Get-Command Get-AppxPackage -ErrorAction SilentlyContinue)) {
    foreach ($package in Get-AppxPackage -ErrorAction SilentlyContinue) {
        if (!$families.ContainsKey($package.PackageFamilyName)) { continue }
        try {
            $manifest = Get-AppxPackageManifest -Package $package -ErrorAction Stop
            foreach ($app in $manifest.Package.Applications.Application) {
                $id = $package.PackageFamilyName + '!' + $app.Id
                if ($packaged.ContainsKey($id) -and $app.Executable -like '*.exe') {
                    $packaged[$id]['foreground'] = [IO.Path]::GetFileName($app.Executable)
                }
            }
        } catch {}
    }
}
$shell = New-Object -ComObject WScript.Shell
$links = @(foreach ($root in @([Environment]::GetFolderPath('Programs'),[Environment]::GetFolderPath('CommonPrograms'))) {
    if ($root -and [IO.Directory]::Exists($root)) {
        foreach ($f in Get-ChildItem -LiteralPath $root -Filter '*.lnk' -File -Recurse -ErrorAction SilentlyContinue) {
            try {
                $target=$shell.CreateShortcut($f.FullName).TargetPath
                if ($target -and [IO.Path]::GetExtension($target) -ieq '.exe') {
                    @{name=$f.BaseName; link=$f.FullName; exe=$target}
                }
            } catch {}
        }
    }
})
@{apps=$apps; links=$links} | ConvertTo-Json -Compress -Depth 3
"""


def powershell_json(script, timeout):
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(executable), "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, check=True, timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)
    return json.loads(result.stdout.decode("utf-8-sig"))


def key(value):
    return sha256(value.casefold().encode()).hexdigest()[:24]


@dataclass(frozen=True)
class Entry:
    name: str
    aumid: str = ""
    link: str = ""
    exe: str = ""
    foreground: str = ""

    @property
    def id(self):
        return key(self.aumid or self.link)

    @property
    def target(self):
        return self.link or ("shell:AppsFolder\\" + self.aumid)


def start_entries(raw):
    # Associate only an unambiguous same-name shortcut. Multiple matching names
    # keep their distinct shell identities to avoid focusing the wrong program.
    by_name = {}
    for item in raw["links"]:
        name = (item.get("name") or "").strip()
        if name and item.get("link") and item.get("exe"):
            by_name.setdefault(name.casefold(), []).append(Entry(name, link=item["link"], exe=item["exe"]))
    counts = {}
    for item in raw["apps"]:
        name = (item.get("name") or "").strip().casefold()
        counts[name] = counts.get(name, 0) + 1
    entries = []
    for item in raw["apps"]:
        name, aumid = (item.get("name") or "").strip(), item.get("id")
        if not name or not aumid:
            continue
        matches = by_name.get(name.casefold(), [])
        if counts[name.casefold()] == 1 and len(matches) == 1:
            link = by_name.pop(name.casefold())[0]
            entries.append(Entry(name, aumid, link.link, link.exe))
        else:
            entries.append(Entry(name, aumid, foreground=item.get("foreground", "")))
    entries.extend(entry for group in by_name.values() for entry in group)
    return {app.id: app for app in sorted(entries, key=lambda e: (e.name.casefold(), e.id))[:500]}


def visible_windows():
    user, kernel = ct.windll.user32, ct.windll.kernel32
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    result, by_pid = {}, {}

    @ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(hwnd, _):
        if not user.IsWindowVisible(wt.HWND(hwnd)) or not user.GetWindowTextLengthW(wt.HWND(hwnd)):
            return True
        pid = wt.DWORD()
        user.GetWindowThreadProcessId(wt.HWND(hwnd), ct.byref(pid))
        if pid.value not in by_pid:
            keys = []
            try:
                path = psutil.Process(pid.value).exe()
                if path:
                    keys.append(path.casefold())
            except psutil.Error:
                pass
            process = kernel.OpenProcess(0x1000, False, pid.value)
            if process:
                try:
                    buf, size = ct.create_unicode_buffer(512), wt.UINT(512)
                    if kernel.GetApplicationUserModelId(wt.HANDLE(process), ct.byref(size), buf) == 0:
                        keys.append(buf.value.casefold())
                finally:
                    kernel.CloseHandle(wt.HANDLE(process))
            by_pid[pid.value] = keys
        for ident in by_pid[pid.value]:
            result.setdefault(ident, hwnd)
        return True
    user.EnumWindows(visit, 0)
    return result


def focus(hwnd):
    user = ct.windll.user32
    handle = wt.HWND(hwnd)
    if user.IsIconic(handle):
        user.ShowWindowAsync(handle, 9)  # SW_RESTORE
    if user.SetForegroundWindow(handle):
        return
    # Attach only for the duration of this focus request and always detach.
    fg = user.GetForegroundWindow
    fg.restype = wt.HWND
    other = user.GetWindowThreadProcessId(wt.HWND(fg()), None)
    own = ct.windll.kernel32.GetCurrentThreadId()
    attached = other and other != own and user.AttachThreadInput(own, other, True)
    try:
        if not user.SetForegroundWindow(handle):
            raise OSError("Windows declined foreground activation")
    finally:
        if attached:
            user.AttachThreadInput(own, other, False)


def shell_icon(target):
    """IShellItemImageFactory handles both virtual AppsFolder items and shortcuts."""
    from PIL import Image

    from uuid import UUID
    import comtypes
    class Bitmap(ct.Structure):
        _fields_ = [("type", wt.LONG), ("width", wt.LONG), ("height", wt.LONG), ("stride", wt.LONG),
                    ("planes", wt.WORD), ("bits", wt.WORD), ("pixels", ct.c_void_p)]
    class Info(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("width", wt.LONG), ("height", wt.LONG), ("planes", wt.WORD),
                    ("bits", wt.WORD), ("compression", wt.DWORD), ("bytes", wt.DWORD), ("x", wt.LONG),
                    ("y", wt.LONG), ("used", wt.DWORD), ("important", wt.DWORD)]
    iid = (ct.c_ubyte*16).from_buffer_copy(UUID("bcc18b79-ba16-442f-80c4-8a59c30c463b").bytes_le)
    factory, hbitmap = ct.c_void_p(), wt.HBITMAP()
    comtypes.CoInitialize()
    try:
        make = ct.oledll.shell32.SHCreateItemFromParsingName
        make(ct.c_wchar_p(target), None, ct.byref(iid), ct.byref(factory))
        table = ct.cast(factory, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
        get = ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, wt.SIZE, wt.DWORD, ct.POINTER(wt.HBITMAP))(table[3])
        if get(factory, wt.SIZE(256, 256), 0x04 | 0x01, ct.byref(hbitmap)) < 0:  # ICONONLY | BIGGERSIZEOK
            return None
        bitmap = Bitmap()
        gdi = ct.windll.gdi32
        if not gdi.GetObjectW(hbitmap, ct.sizeof(bitmap), ct.byref(bitmap)):
            return None
        w, h = bitmap.width, bitmap.height
        if not 0 < w <= 2048 or not 0 < h <= 2048:
            return None
        gdi.CreateCompatibleDC.restype = wt.HDC
        dc = wt.HDC(gdi.CreateCompatibleDC(None))
        try:
            pixels = ct.create_string_buffer(w*h*4)
            info = Info(ct.sizeof(Info), w, -h, 1, 32)
            if gdi.GetDIBits(dc, hbitmap, 0, h, pixels, ct.byref(info), 0) != h:
                return None
        finally:
            gdi.DeleteDC(dc)
        image = Image.frombytes("RGBA", (w,h), pixels.raw, "raw", "BGRA")
        image = image.resize((256,256), Image.Resampling.LANCZOS)
        buf = BytesIO()
        image.save(buf, format="PNG")
        if buf.tell() > 65536:
            buf = BytesIO()
            image.quantize(256).save(buf, format="PNG")
        return buf.getvalue()
    finally:
        if hbitmap:
            ct.windll.gdi32.DeleteObject(hbitmap)
        if factory:
            release = ct.WINFUNCTYPE(wt.ULONG, ct.c_void_p)(table[2])
            release(factory)
        comtypes.CoUninitialize()


class WindowsInventory:
    def __init__(self):
        self.entries = {}
        self.vendor_batteries = {}
        self.lock = Lock()

    def can_launch(self):
        return bool(ct.windll.user32.GetShellWindow())

    def list_apps(self):
        entries = start_entries(powershell_json(START_MENU, 20))
        windows = visible_windows()
        with self.lock:
            self.entries = entries
        return [{"id": app.id, "name": app.name[:200],
                 "foreground_id": name if (name := ntpath.basename(app.exe or app.foreground).lower()) and len(name) <= 128 else None,
                 "running": bool(windows.get(app.exe.casefold()) or windows.get(app.aumid.casefold()))}
                for app in entries.values()]

    def entry(self, app_id):
        with self.lock:
            return self.entries[app_id]

    def app_icon(self, app_id):
        entry = self.entry(app_id)
        for path in dict.fromkeys((entry.target, entry.exe)):
            if path:
                try:
                    image = shell_icon(path)
                    if image:
                        return image
                except OSError:
                    pass

    def launch_app(self, app_id):
        app = self.entry(app_id)
        windows = visible_windows()
        window = windows.get(app.aumid.casefold()) or windows.get(app.exe.casefold())
        if window:
            focus(window)
        else:
            os.startfile(app.target)

    def peripherals(self, vendor_hid=True, include_phones=False):
        from .peripherals_windows import collect
        return collect(vendor_hid, include_phones, vendor_batteries=self.vendor_batteries)
