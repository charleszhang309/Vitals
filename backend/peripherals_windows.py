"""Connected Bluetooth devices and bounded, read-only receiver samples."""

import asyncio
from contextlib import suppress
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from uuid import UUID

from .inventory_models import VENDOR_SLEEP_LIMIT
from .inventory_windows import key


SERVICE = UUID("0000180f-0000-1000-8000-00805f9b34fb")
LEVEL = UUID("00002a19-0000-1000-8000-00805f9b34fb")
CONNECTED = "System.Devices.Aep.IsConnected"
ADDRESS = "System.Devices.Aep.DeviceAddress"
LE_CATEGORY = "System.Devices.Aep.Bluetooth.Le.Appearance.Category"
BLUETOOTH_ADDRESS = re.compile(r"dev_([a-f0-9]{12})(?![a-f0-9])", re.I)
GATEWAY = re.compile(r"hands[- ]free\s+ag|hfp\s+(?:ag|gateway)|audio gateway|0000111f-|00001112-", re.I)
PHONE = re.compile(r"\b(?:iPhone|phone|smartphone|Android|Pixel\s+\d)\b", re.I)
COMPUTER = re.compile(r"\b(?:computer|laptop|MacBook|desktop PC)\b", re.I)


@dataclass(frozen=True)
class BluetoothEndpoint:
    name: str
    major: int | None = None  # Classic Bluetooth Class of Device major class
    category: int | None = None  # BLE Appearance category

    def visible(self, include_phones):
        if self.major == 1 or self.category == 2 or (self.major is None and COMPUTER.search(self.name)):
            return False
        phone = self.major == 2 or self.category == 1 or (self.major is None and PHONE.search(self.name))
        return not GATEWAY.search(self.name) and (include_phones or not phone)


def row(identity, name, percent, source, *, kind=None, charging=None):
    if type(percent) is not int or not 0 <= percent <= 100 or not name:
        return None
    words = name.casefold()
    kind = kind or next((kind for kind, terms in (
        ("earbuds", ("earbud", "airpods", "buds")), ("headset", ("headset", "headphone", "耳机")),
        ("keyboard", ("keyboard", "键盘")), ("mouse", ("mouse", "鼠标")), ("controller", ("controller", "gamepad", "手柄")),
    ) if any(term in words for term in terms)), "other")
    now = datetime.now(timezone.utc)
    return {"id": key(identity), "name": name[:200], "kind": kind, "battery": percent,
            "charging": charging, "parts": None, "source": source, "updated_at": now,
            "connected": True, "last_seen": now}


def pnp_sample(connected, instance, name, level, include_phones=False):
    address = BLUETOOTH_ADDRESS.search(instance)
    endpoint = connected.get(address[1].casefold()) if address else None
    if endpoint is None or GATEWAY.search(f"{instance} {name}") or not endpoint.visible(include_phones):
        return None
    return row(address[1], endpoint.name or name, level, "bluetooth")


def pnp_rows(connected, include_phones=False):
    if not connected:
        return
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
            address = BLUETOOTH_ADDRESS.search(instance)
            if not instance.startswith("bth") or not address or address[1] not in connected:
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
            yield pnp_sample(connected, instance, name.value, level.value, include_phones)
    finally:
        setup.SetupDiDestroyDeviceInfoList(handle)


def classic_endpoints():
    class Search(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("authenticated", wt.BOOL), ("remembered", wt.BOOL),
                    ("unknown", wt.BOOL), ("connected", wt.BOOL), ("inquiry", wt.BOOL),
                    ("timeout", wt.BYTE), ("radio", wt.HANDLE)]

    class Device(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("address", ct.c_uint64), ("cod", wt.ULONG),
                    ("connected", wt.BOOL), ("remembered", wt.BOOL), ("authenticated", wt.BOOL),
                    ("seen", wt.WORD * 8), ("used", wt.WORD * 8), ("name", wt.WCHAR * 248)]

    api = ct.WinDLL("bthprops.cpl", use_last_error=True)
    api.BluetoothFindFirstDevice.argtypes = [ct.POINTER(Search), ct.POINTER(Device)]
    api.BluetoothFindFirstDevice.restype = wt.HANDLE
    api.BluetoothFindNextDevice.argtypes = [wt.HANDLE, ct.POINTER(Device)]
    api.BluetoothFindDeviceClose.argtypes = [wt.HANDLE]
    device = Device(size=ct.sizeof(Device))
    handle = api.BluetoothFindFirstDevice(ct.byref(Search(size=ct.sizeof(Search), connected=True)), ct.byref(device))
    found = {}
    if handle:
        try:
            while True:
                if device.connected and device.address:
                    found[f"{device.address:012x}"] = BluetoothEndpoint(device.name, major=(device.cod >> 8) & 31)
                if not api.BluetoothFindNextDevice(handle, ct.byref(device)):
                    break
        finally:
            api.BluetoothFindDeviceClose(handle)
    return found


def ble_endpoint(info):
    from winrt.system import unbox_boolean, unbox_string
    from winrt.windows.foundation import IPropertyValue

    props = info.properties
    try:
        if not unbox_boolean(props[CONNECTED]):
            return None
        address = unbox_string(props[ADDRESS]).replace(":", "").replace("-", "").casefold()
    except (KeyError, TypeError, OSError):
        return None
    if not re.fullmatch(r"[0-9a-f]{12}", address):
        return None
    category = None
    with suppress(KeyError, AttributeError, TypeError, OSError):
        category = props[LE_CATEGORY].as_(IPropertyValue).get_uint32()
    return address, BluetoothEndpoint(info.name, category=category)


async def ble_endpoints():
    from winrt.windows.devices.bluetooth import BluetoothConnectionStatus, BluetoothLEDevice
    from winrt.windows.devices.enumeration import DeviceInformation, DeviceInformationKind

    query = BluetoothLEDevice.get_device_selector_from_connection_status(BluetoothConnectionStatus.CONNECTED)
    found = await DeviceInformation.find_all_async(query, [CONNECTED, ADDRESS, LE_CATEGORY],
                                                   DeviceInformationKind.ASSOCIATION_ENDPOINT)
    samples = {}
    for info in found:
        if sample := ble_endpoint(info):
            address, endpoint = sample
            samples[address] = info.id, endpoint
    return samples


async def ble_rows(endpoints, include_phones):
    from winrt.windows.devices.bluetooth import BluetoothConnectionStatus, BluetoothLEDevice
    from winrt.windows.storage.streams import DataReader

    async def read(device_id, endpoint):
        device = await BluetoothLEDevice.from_id_async(device_id)
        if not device:
            return None
        try:
            if device.connection_status != BluetoothConnectionStatus.CONNECTED:
                return None
            if endpoint.category is None and device.appearance is not None:
                endpoint = BluetoothEndpoint(endpoint.name, category=device.appearance.category)
            if not endpoint.visible(include_phones):
                return None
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
                            if device.connection_status == BluetoothConnectionStatus.CONNECTED:
                                return row(f"{device.bluetooth_address:012x}", endpoint.name or device.name, level, "bluetooth")
            finally:
                for service in services.services:
                    service.close()
        finally:
            device.close()
    results = await asyncio.gather(*(asyncio.wait_for(read(device_id, endpoint), 3)
                                     for device_id, endpoint in list(endpoints.values())[:16]),
                                   return_exceptions=True)
    return [result for result in results if isinstance(result, dict)]


async def bluetooth_rows(include_phones):
    classic, ble = {}, {}
    with suppress(OSError):
        classic = classic_endpoints()
    with suppress(OSError, TimeoutError, ImportError):
        ble = await asyncio.wait_for(ble_endpoints(), 3)
    connected = {address: endpoint for address, (_, endpoint) in ble.items()}
    connected.update(classic)
    pnp = list(pnp_rows(connected, include_phones))
    # Apply classic class information to dual-mode devices as well.
    eligible = {address: pair for address, pair in ble.items() if connected[address].visible(include_phones)}
    with suppress(OSError, ImportError):
        pnp.extend(await ble_rows(eligible, include_phones))
    return pnp


def collect(vendor_hid=True, include_phones=False, *, vendor_batteries=None):
    devices = {}
    def append(rows):
        for item in rows:
            if item:
                devices[item["id"]] = item
    with suppress(Exception):
        append(asyncio.run(bluetooth_rows(include_phones)))
    if vendor_batteries is None:
        vendor_batteries = {}
    if vendor_hid:
        from .peripheral_hid import battery_reports
        present = set()
        single_devices = {}
        try:
            for receiver, (path, name, kind, level, charging, vendor), single_device in battery_reports(present):
                sample = row(path, name, level, vendor, kind=kind, charging=charging)
                if sample:
                    vendor_batteries[sample["id"]] = receiver, sample
                    devices[sample["id"]] = sample
                    if single_device:
                        single_devices[receiver] = sample["id"]
        except Exception:
            present = None  # A failed enumeration cannot confirm an unplug.
        cutoff = datetime.now(timezone.utc) - VENDOR_SLEEP_LIMIT
        for device_id, (receiver, sample) in list(vendor_batteries.items()):
            replaced = receiver in single_devices and single_devices[receiver] != device_id
            if replaced or sample["updated_at"] <= cutoff or (present is not None and receiver not in present):
                del vendor_batteries[device_id]
            elif device_id not in devices:
                devices[device_id] = {**sample, "asleep": True}
    else:
        vendor_batteries.clear()
    def display_order(item):
        return item["name"].casefold(), item["id"]

    selected = sorted(devices.values(), key=lambda item: (item.get("asleep", False), *display_order(item)))[:16]
    return sorted(selected, key=display_order)
