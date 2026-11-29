"""Inspect vendor receiver descriptors; read only declared percentage usages.

Some receivers require vendor output commands to discover devices. Such receivers
are intentionally skipped if neither PnP nor a readable HID report exports charge.
"""

import ctypes as ct
from ctypes import wintypes as wt
import re


class HidCaps(ct.Structure):
    _fields_ = [("usage", wt.USHORT), ("page", wt.USHORT), ("input", wt.USHORT),
                ("output", wt.USHORT), ("feature", wt.USHORT), ("reserved", wt.USHORT*17),
                ("nodes", wt.USHORT), ("reports", wt.USHORT*9)]


class ValueCaps(ct.Structure):
    _fields_ = [("page", wt.USHORT), ("report", ct.c_ubyte), ("alias", ct.c_ubyte),
                ("bitfield", wt.USHORT), ("link", wt.USHORT), ("link_usage", wt.USHORT),
                ("link_page", wt.USHORT), ("flags", ct.c_ubyte*6), ("bits", wt.USHORT),
                ("count", wt.USHORT), ("reserved", wt.USHORT*5), ("units_exp", wt.ULONG),
                ("units", wt.ULONG), ("minimum", wt.LONG), ("maximum", wt.LONG),
                ("physical_min", wt.LONG), ("physical_max", wt.LONG), ("usages", wt.USHORT*8)]


def read_level(hid, handle, parsed):
    caps = HidCaps()
    if hid.HidP_GetCaps(parsed, ct.byref(caps)) < 0:
        return None
    for report_type, size, read in [(2, caps.feature, hid.HidD_GetFeature),
                                    (0, caps.input, hid.HidD_GetInputReport)]:
        if not 1 <= size <= 4096:
            continue
        # HID Usage Tables, Battery System: Relative State Of Charge (0x64)
        # or Remaining Capacity (0x66) explicitly advertised as 0..100.
        for usage in (0x64, 0x66):
            values = (ValueCaps*8)()
            count = wt.USHORT(len(values))
            if hid.HidP_GetSpecificValueCaps(report_type, 0x85, 0, usage, values, ct.byref(count), parsed) < 0:
                continue
            for capability in values[:count.value]:
                if (capability.minimum, capability.maximum, capability.count) != (0, 100, 1):
                    continue
                report = (ct.c_ubyte*size)()
                report[0] = capability.report
                if not read(handle, report, size):
                    continue
                level = wt.ULONG()
                status = hid.HidP_GetUsageValue(report_type, 0x85, capability.link, usage,
                                                ct.byref(level), parsed, report, size)
                if status >= 0 and level.value <= 100:
                    return level.value
    return None


def battery_reports(vendors):
    hid, cfg, kernel = ct.windll.hid, ct.windll.cfgmgr32, ct.windll.kernel32
    guid, length = (ct.c_ubyte*16)(), wt.ULONG()
    hid.HidD_GetHidGuid(guid)
    if cfg.CM_Get_Device_Interface_List_SizeW(ct.byref(length), guid, None, 0) or not 1 < length.value < 1024*1024:
        return
    paths = ct.create_unicode_buffer(length.value)
    if cfg.CM_Get_Device_Interface_ListW(guid, None, paths, length, 0):
        return
    kernel.CreateFileW.restype = wt.HANDLE
    for path in paths[:].split("\0"):
        vendor = re.search(r"vid_([0-9a-f]{4})", path.casefold())
        if not vendor or vendor[1] not in vendors:
            continue
        # GENERIC_READ, shared read and write. Never acquire an exclusive handle.
        raw = kernel.CreateFileW(ct.c_wchar_p(path), wt.DWORD(0x80000000), 3, None, 3, 0, None)
        if raw in (None, wt.HANDLE(-1).value):
            continue
        handle, parsed = wt.HANDLE(raw), ct.c_void_p()
        try:
            if hid.HidD_GetPreparsedData(handle, ct.byref(parsed)):
                level = read_level(hid, handle, parsed)
                if level is not None:
                    name = ct.create_unicode_buffer(128)
                    hid.HidD_GetProductString(handle, name, ct.sizeof(name))
                    yield path, name.value or vendors[vendor[1]], level, vendors[vendor[1]]
        finally:
            if parsed:
                hid.HidD_FreePreparsedData(parsed)
            kernel.CloseHandle(handle)
