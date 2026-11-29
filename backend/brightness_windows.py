"""Read active Windows panels; send only the standard luminance command."""

import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import subprocess


class BrightnessError(Exception):
    pass


def _id(kind, identity):
    return kind + "-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def _percent(current, change):
    if change.mode == "step":
        return min(100, max(0, current + change.value))
    return change.value


# PowerShell source is constant. Commands receive a previously enumerated panel
# instance and a validated number as JSON on stdin, never interpolated source.
_WMI_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$change = [Console]::In.ReadToEnd() | ConvertFrom-Json
$panels = @(Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightness -OperationTimeoutSec 2)
if ($change.instance) {
    $panel = $panels | Where-Object { $_.Active -and $_.InstanceName -ceq $change.instance } | Select-Object -First 1
    $method = Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightnessMethods -OperationTimeoutSec 2 |
        Where-Object { $_.Active -and $_.InstanceName -ceq $change.instance } | Select-Object -First 1
    if (!$panel -or !$method) { exit 1 }
    $level = $panel.Level | Sort-Object { [Math]::Abs([int]$_ - [int]$change.percent) } | Select-Object -First 1
    $result = Invoke-CimMethod -InputObject $method -MethodName WmiSetBrightness -OperationTimeoutSec 2 -Arguments @{
        Timeout = [uint32]0; Brightness = [byte]$level
    }
    if ($result.ReturnValue -ne 0) { exit 1 }
} else {
    $methods = @(Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightnessMethods -OperationTimeoutSec 2 |
        Where-Object Active | ForEach-Object InstanceName)
    $items = @($panels | Where-Object { $_.Active -and $methods -contains $_.InstanceName } |
        ForEach-Object { @{ instance = $_.InstanceName; percent = [int]$_.CurrentBrightness } })
    ConvertTo-Json -Compress -InputObject $items
}
"""


def _wmi(change):
    program = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(program), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _WMI_SCRIPT],
        input=json.dumps(change), capture_output=True, encoding="utf-8", errors="replace",
        timeout=5, creationflags=subprocess.CREATE_NO_WINDOW, check=True,
    )
    return json.loads(result.stdout) if not change else None


class PhysicalMonitor(ct.Structure):
    _fields_ = [("handle", wt.HANDLE), ("description", wt.WCHAR * 128)]


class MonitorInfo(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("monitor", wt.RECT), ("work", wt.RECT),
                ("flags", wt.DWORD), ("device", wt.WCHAR * 32)]


class DisplayDevice(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("name", wt.WCHAR * 32), ("description", wt.WCHAR * 128),
                ("flags", wt.DWORD), ("device_id", wt.WCHAR * 128), ("key", wt.WCHAR * 128)]


def _ddc(change=None, internal=()):
    user = ct.WinDLL("user32", use_last_error=True)
    dx = ct.WinDLL("dxva2", use_last_error=True)
    # Explicit handle-sized signatures matter on x64.
    callback_type = ct.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ct.POINTER(wt.RECT), wt.LPARAM)
    user.EnumDisplayMonitors.argtypes = [wt.HDC, ct.POINTER(wt.RECT), callback_type, wt.LPARAM]
    user.GetMonitorInfoW.argtypes = [wt.HMONITOR, ct.POINTER(MonitorInfo)]
    user.EnumDisplayDevicesW.argtypes = [wt.LPCWSTR, wt.DWORD, ct.POINTER(DisplayDevice), wt.DWORD]
    dx.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [wt.HMONITOR, ct.POINTER(wt.DWORD)]
    dx.GetPhysicalMonitorsFromHMONITOR.argtypes = [wt.HMONITOR, wt.DWORD, ct.POINTER(PhysicalMonitor)]
    dx.DestroyPhysicalMonitors.argtypes = [wt.DWORD, ct.POINTER(PhysicalMonitor)]
    dx.GetVCPFeatureAndVCPFeatureReply.argtypes = [
        wt.HANDLE, wt.BYTE, ct.POINTER(wt.DWORD), ct.POINTER(wt.DWORD), ct.POINTER(wt.DWORD)
    ]
    dx.SetVCPFeature.argtypes = [wt.HANDLE, wt.BYTE, wt.DWORD]
    # Enumerate HMONITORs first so Python exceptions never cross a callback.
    monitors = []
    def collect(monitor, dc, rect, data):
        monitors.append(monitor)
        return True
    if not user.EnumDisplayMonitors(None, None, callback_type(collect), 0):
        return []
    rows = []
    for monitor in monitors:
        info = MonitorInfo(size=ct.sizeof(MonitorInfo))
        count = wt.DWORD()
        if not user.GetMonitorInfoW(monitor, ct.byref(info)):
            continue
        if not dx.GetNumberOfPhysicalMonitorsFromHMONITOR(monitor, ct.byref(count)) or not 0 < count.value <= 32:
            continue
        physical = (PhysicalMonitor * count.value)()
        if not dx.GetPhysicalMonitorsFromHMONITOR(monitor, count.value, physical):
            continue
        try:
            for i, item in enumerate(physical):
                device = DisplayDevice(size=ct.sizeof(DisplayDevice))
                user.EnumDisplayDevicesW(info.device, i, ct.byref(device), 1)
                # EDD_GET_DEVICE_INTERFACE_NAME gives DISPLAY#model#instance#guid.
                parts = device.device_id.casefold().split("#")
                if len(parts) >= 3 and any(s.lower().startswith("display\\" + parts[1] + "\\" + parts[2] + "_") for s in internal):
                    continue
                key = _id("ddc", device.device_id or f"{info.device}:{item.description}:{i}")
                current, maximum = wt.DWORD(), wt.DWORD()
                if not dx.GetVCPFeatureAndVCPFeatureReply(item.handle, 0x10, None, ct.byref(current), ct.byref(maximum)):
                    continue
                if not maximum.value or current.value > maximum.value:
                    continue
                percent = round(current.value * 100 / maximum.value)
                if change is not None and change.display in {"all", key}:
                    raw = round(_percent(percent, change) * maximum.value / 100)
                    if not dx.SetVCPFeature(item.handle, 0x10, raw):
                        raise BrightnessError("显示器未接受亮度设置")
                rows.append({"id": key, "name": item.description or device.description or info.device,
                             "kind": "external", "percent": percent})
        finally:
            dx.DestroyPhysicalMonitors(count.value, physical)
    return rows


def brightness(change=None):
    try:
        internal = _wmi({})
    except (OSError, ValueError, subprocess.SubprocessError):
        internal = []
    rows = []
    for i, panel in enumerate(internal):
        key = _id("wmi", panel["instance"])
        percent = panel["percent"]
        if change is not None and change.display in {"all", key}:
            try:
                _wmi({"instance": panel["instance"], "percent": _percent(percent, change)})
            except (OSError, ValueError, subprocess.SubprocessError):
                raise BrightnessError("显示器未接受亮度设置") from None
        rows.append({"id": key, "name": f"内置显示器 {i + 1}", "kind": "internal", "percent": percent})
    rows.extend(_ddc(change, [p["instance"] for p in internal]))
    if change is not None:
        if not any(change.display in {"all", row["id"]} for row in rows):
            raise BrightnessError("找不到可调节的显示器")
        return brightness()
    return {"displays": rows[:32]}
