"""Read-only PnP, BLE Battery Service and descriptor-backed receiver samples."""

import asyncio
from contextlib import suppress
import ctypes as ct
from ctypes import wintypes as wt
from datetime import datetime, timezone
import re
from uuid import UUID

from .inventory_windows import key


VENDORS = {"046d": "logitech", "1532": "razer", "0b05": "rog"}
SERVICE = UUID("0000180f-0000-1000-8000-00805f9b34fb")
LEVEL = UUID("00002a19-0000-1000-8000-00805f9b34fb")


def row(identity, name, percent, source, label=""):
    if type(percent) is not int or not 0 <= percent <= 100 or not name:
        return None
    words = (label+" "+name).casefold()
    kind = next((kind for kind, terms in (
        ("earbuds", ("earbud", "airpods", "buds")), ("headset", ("headset", "headphone", "耳机")),
        ("keyboard", ("keyboard", "键盘")), ("mouse", ("mouse", "鼠标")), ("controller", ("controller", "gamepad", "手柄")),
    ) if any(term in words for term in terms)), "other")
    return {"id": key(identity), "name": name[:200], "kind": kind, "battery": percent,
            "charging": None, "parts": None, "source": source, "updated_at": datetime.now(timezone.utc)}


def pnp_rows(vendor_hid):
    class DevInfo(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("guid", ct.c_ubyte*16), ("instance", wt.DWORD), ("reserved", ct.c_size_t)]
    class PropKey(ct.Structure):
        _fields_ = [("guid", ct.c_ubyte*16), ("pid", wt.DWORD)]
    battery = PropKey((ct.c_ubyte*16).from_buffer_copy(UUID("104ea319-6ee2-4701-bd47-8ddbf425bbe5").bytes_le), 2)
    setup = ct.windll.setupapi
    setup.SetupDiGetClassDevsW.restype = wt.HANDLE
    handle = wt.HANDLE(setup.SetupDiGetClassDevsW(None, None, None, 0x06))  # PRESENT | ALLCLASSES
    if handle.value in (None, wt.HANDLE(-1).value):
        return
    try:
        info, index = DevInfo(ct.sizeof(DevInfo)), 0
        while setup.SetupDiEnumDeviceInfo(handle, index, ct.byref(info)):
            index += 1
            ident = ct.create_unicode_buffer(256)
            if not setup.SetupDiGetDeviceInstanceIdW(handle, ct.byref(info), ident, len(ident), None):
                continue
            instance = ident.value.casefold()
            match = re.search(r"vid_([0-9a-f]{4})", instance)
            vendor = VENDORS.get(match[1]) if match else None
            if not (instance.startswith("bth") or (vendor_hid and vendor and instance.startswith("hid\\"))):
                continue
            level, kind, size = wt.DWORD(), wt.ULONG(), wt.DWORD()
            if not setup.SetupDiGetDevicePropertyW(handle, ct.byref(info), ct.byref(battery), ct.byref(kind),
                                                    ct.byref(level), 4, ct.byref(size), 0):
                continue
            if kind.value not in (3, 5, 7) or size.value not in (1, 2, 4):
                continue
            name = ct.create_unicode_buffer(256)
            for prop in (12, 0):  # SPDRP_FRIENDLYNAME, SPDRP_DEVICEDESC
                if setup.SetupDiGetDeviceRegistryPropertyW(handle, ct.byref(info), prop, None, name, ct.sizeof(name), None):
                    break
            addr = re.search(r"dev_([0-9a-f]{12})", instance)
            yield row(addr[1] if addr else instance, name.value, level.value,
                      vendor if instance.startswith("hid\\") else "bluetooth")
    finally:
        setup.SetupDiDestroyDeviceInfoList(handle)


async def ble_rows():
    from winrt.windows.devices.bluetooth import BluetoothConnectionStatus, BluetoothLEDevice
    from winrt.windows.devices.enumeration import DeviceInformation
    from winrt.windows.storage.streams import DataReader

    query = BluetoothLEDevice.get_device_selector_from_connection_status(BluetoothConnectionStatus.CONNECTED)
    devices = await DeviceInformation.find_all_async_aqs_filter(query)

    async def read(info):
        device = await BluetoothLEDevice.from_id_async(info.id)
        if not device:
            return None
        try:
            services = await device.get_gatt_services_for_uuid_async(SERVICE)
            try:
                for service in services.services:
                    chars = await service.get_characteristics_for_uuid_async(LEVEL)
                    for char in chars.characteristics:
                        result = await char.read_value_async()
                        if result.status == 0 and result.value and result.value.length == 1:
                            reader = DataReader.from_buffer(result.value)
                            try:
                                level = reader.read_byte()
                            finally:
                                reader.close()
                            return row(f"{device.bluetooth_address:012x}", device.name, level, "bluetooth")
            finally:
                for service in services.services:
                    service.close()
        finally:
            device.close()
    results = await asyncio.gather(*(asyncio.wait_for(read(info), 4) for info in list(devices)[:16]),
                                   return_exceptions=True)
    return [result for result in results if isinstance(result, dict)]


def collect(vendor_hid=True):
    devices = {}
    def append(rows):
        for item in rows:
            if item:
                devices[item["id"]] = item
    with suppress(Exception):
        append(pnp_rows(vendor_hid))
    with suppress(Exception):
        append(asyncio.run(asyncio.wait_for(ble_rows(), 6)))
    if vendor_hid:
        from .peripheral_hid import battery_reports
        with suppress(Exception):
            append(row(path, name, level, vendor) for path, name, level, vendor in battery_reports(VENDORS))
    return sorted(devices.values(), key=lambda item: (item["name"].casefold(), item["id"]))[:16]
