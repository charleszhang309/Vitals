"""Windows HID metadata and bounded shared I/O for allowlisted receivers."""

from collections import defaultdict
from contextlib import ExitStack, contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from functools import lru_cache
import re
from time import monotonic, sleep

from . import peripheral_queries as queries


MATCH = re.compile(r"vid_(046d|1532|0b05)&pid_([0-9a-f]{4})(?:&mi_([0-9a-f]{2}))?", re.I)
INVALID_HANDLE = wt.HANDLE(-1).value
SET_FEATURE, GET_FEATURE = 0xB0191, 0xB0192  # Windows HID class IOCTLs
REQUEST_SECONDS = 0.30
_failed = set()


class HidCaps(ct.Structure):
    _fields_ = [("usage", wt.USHORT), ("page", wt.USHORT), ("input", wt.USHORT),
                ("output", wt.USHORT), ("feature", wt.USHORT), ("reserved", wt.USHORT * 17),
                ("counts", wt.USHORT * 10)]


class Overlapped(ct.Structure):
    _fields_ = [("internal", ct.c_size_t), ("internal_high", ct.c_size_t),
                ("offset", wt.DWORD), ("offset_high", wt.DWORD), ("event", wt.HANDLE)]


@dataclass(frozen=True)
class Interface:
    path: str
    vid: int
    pid: int
    number: int | None
    page: int
    usage: int
    product: str
    input_size: int
    output_size: int
    feature_size: int
    serial: str = ""

    @property
    def key(self):
        # Collections on the same composite USB interface share this instance prefix.
        parts = self.path.casefold().split("#")
        return parts[2].rsplit("&", 1)[0] if len(parts) >= 3 else self.path


@lru_cache(maxsize=1)
def libraries():
    hid = ct.WinDLL("hid", use_last_error=True)
    cfg = ct.WinDLL("cfgmgr32", use_last_error=True)
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    ptr = ct.c_void_p
    handle, dword, boolean = wt.HANDLE, wt.DWORD, wt.BOOL
    kernel.CreateFileW.argtypes = [wt.LPCWSTR, dword, dword, ptr, dword, dword, handle]
    kernel.CreateFileW.restype = handle
    kernel.CreateEventW.argtypes = [ptr, boolean, boolean, wt.LPCWSTR]
    kernel.CreateEventW.restype = handle
    kernel.CloseHandle.argtypes = [handle]
    op, count = ct.POINTER(Overlapped), ct.POINTER(dword)
    kernel.ReadFile.argtypes = kernel.WriteFile.argtypes = [handle, ptr, dword, count, op]
    kernel.DeviceIoControl.argtypes = [handle, dword, ptr, dword, ptr, dword, count, op]
    kernel.GetOverlappedResultEx.argtypes = [handle, op, count, dword, boolean]
    kernel.GetOverlappedResult.argtypes = [handle, op, count, boolean]
    kernel.CancelIoEx.argtypes = [handle, op]
    hid.HidD_GetPreparsedData.argtypes = [handle, ct.POINTER(ptr)]
    hid.HidD_FreePreparsedData.argtypes = [ptr]
    hid.HidD_GetProductString.argtypes = [handle, ptr, dword]
    hid.HidD_GetSerialNumberString.argtypes = [handle, ptr, dword]
    return hid, cfg, kernel


@contextmanager
def open_shared(path, access=0, flags=0):
    kernel = libraries()[2]
    handle = kernel.CreateFileW(path, access, 3, None, 3, flags, None)
    if handle in (None, INVALID_HANDLE):
        raise ct.WinError(ct.get_last_error())
    try:
        yield handle
    finally:
        kernel.CloseHandle(handle)


def interfaces(present):
    hid, cfg, _ = libraries()
    guid, length = (ct.c_ubyte * 16)(), wt.ULONG()
    hid.HidD_GetHidGuid(guid)
    if cfg.CM_Get_Device_Interface_List_SizeW(ct.byref(length), guid, None, 0) or length.value >= 1024 * 1024:
        raise OSError("HID interface list unavailable")
    if length.value <= 1:
        return
    paths = ct.create_unicode_buffer(length.value)
    if cfg.CM_Get_Device_Interface_ListW(guid, None, paths, length, 0):
        raise OSError("HID interface list unavailable")
    for path in paths[:].split("\0"):
        match = MATCH.search(path)
        normalized = path.casefold()
        if match is None or not normalized.startswith("\\\\?\\hid#vid_"):
            continue
        present.add(normalized)
        vendor, product, number = (int(value, 16) if value else None for value in match.groups())
        try:
            with open_shared(path) as handle:
                caps, parsed = HidCaps(), ct.c_void_p()
                name = ct.create_unicode_buffer(128)
                hid.HidD_GetProductString(handle, name, ct.sizeof(name))
                if not hid.HidD_GetPreparsedData(handle, ct.byref(parsed)):
                    continue
                try:
                    if hid.HidP_GetCaps(parsed, ct.byref(caps)) >= 0:
                        serial = ct.create_unicode_buffer(128)
                        if vendor == 0x1532 and product == queries.RAZER_DOCK and number == 3:
                            hid.HidD_GetSerialNumberString(handle, serial, ct.sizeof(serial))
                        yield Interface(path, vendor, product, number, caps.page, caps.usage, name.value,
                                        caps.input, caps.output, caps.feature, serial.value)
                finally:
                    hid.HidD_FreePreparsedData(parsed)
        except OSError:
            continue


class Exchange:
    def __init__(self, handle, interface):
        self.handle = handle
        self.interface = interface
        self.kernel = libraries()[2]

    def _io(self, deadline, function, *args):
        timeout = int((deadline - monotonic()) * 1000)
        if timeout <= 0:
            raise TimeoutError("HID query timed out")
        event = self.kernel.CreateEventW(None, True, False, None)
        if not event:
            raise ct.WinError(ct.get_last_error())
        op, size = Overlapped(event=event), wt.DWORD()
        try:
            if function(self.handle, *args, ct.byref(size), ct.byref(op)):
                return size.value
            if ct.get_last_error() != 997:  # ERROR_IO_PENDING
                raise ct.WinError(ct.get_last_error())
            if self.kernel.GetOverlappedResultEx(self.handle, ct.byref(op), ct.byref(size), timeout, False):
                return size.value
            error = ct.get_last_error()
            # Keep the overlapped buffers alive until Windows acknowledges cancellation.
            self.kernel.CancelIoEx(self.handle, ct.byref(op))
            self.kernel.GetOverlappedResult(self.handle, ct.byref(op), ct.byref(size), True)
            if error == 258:  # WAIT_TIMEOUT
                raise TimeoutError("HID query timed out")
            raise ct.WinError(error)
        finally:
            self.kernel.CloseHandle(event)

    def packet(self, frame, accepts, short=None):
        if len(frame) != self.interface.output_size or not 1 <= self.interface.input_size <= 64:
            raise ValueError("Report size differs from the known receiver descriptor")
        deadline = monotonic() + REQUEST_SECONDS
        output = ct.create_string_buffer(frame, len(frame))
        if self._io(deadline, self.kernel.WriteFile, output, len(frame)) != len(frame):
            raise OSError("Incomplete HID query")
        ports = (self, short) if short else (self,)
        buffers = [ct.create_string_buffer(port.interface.input_size) for port in ports]
        while monotonic() < deadline:
            for port, received in zip(ports, buffers):
                limit = min(deadline, monotonic() + 0.015) if short else deadline
                try:
                    nbytes = port._io(limit, port.kernel.ReadFile, received, len(received))
                except TimeoutError:
                    continue
                if not nbytes:
                    raise OSError("HID endpoint disconnected")
                reply = received.raw[:nbytes]
                if accepts(reply):
                    return reply
        raise TimeoutError("HID query timed out")

    def feature(self, frame, accepts):
        if len(frame) != self.interface.feature_size or len(frame) != 91:
            raise ValueError("Feature size differs from the known receiver descriptor")
        deadline = monotonic() + REQUEST_SECONDS
        output = ct.create_string_buffer(frame, len(frame))
        response = ct.create_string_buffer(len(frame))
        for _ in range(3):
            attempt_end = min(deadline, monotonic() + 0.10)
            if monotonic() >= attempt_end:
                break
            self._io(deadline, self.kernel.DeviceIoControl, SET_FEATURE, output, len(output), None, 0)
            while monotonic() < attempt_end:
                self._io(deadline, self.kernel.DeviceIoControl, GET_FEATURE, response, len(response), response, len(response))
                reply = response.raw
                if accepts(reply):
                    return reply
                response[0] = b"\0"
                # Synapse can replace the shared reply with an RGB update while a mouse responds.
                sleep(0.002)
        raise TimeoutError("HID feature query timed out")


@contextmanager
def connect(interface):
    with open_shared(interface.path, 0xC0000000, 0x40000000) as handle:
        yield Exchange(handle, interface)


def razer_viper(interface):
    with connect(interface) as port:
        def query(command):
            frame = queries.razer_frame(7, command)
            return queries.razer_value(port.feature(frame, lambda reply: queries.razer_value(reply, command) is not None), command)

        raw = query(0x80)
        if raw is None:
            raise TimeoutError("Mouse did not return a current battery response")
        try:
            charging = query(0x84)
        except OSError:
            charging = None
        return [(interface.key, "Razer Viper V4 Pro", "mouse", round(raw * 100 / 255),
                 bool(charging) if charging in (0, 1) else None, "razer")]


def razer_dock(interface):
    with connect(interface) as port:
        def query(group, command):
            frame = queries.razer_frame(group, command, dock=True)

            def decode(reply):
                return queries.razer_dock_payload(reply, group, command)

            return decode(port.feature(frame, lambda reply: decode(reply) is not None))

        def unit_serial():
            paired = query(0, 0xBF)
            # Only this single connected Basilisk route is supported by the capture.
            if paired != bytes.fromhex("02 01 00 e3 00 ff ff").ljust(31, b"\0"):
                raise TimeoutError("Dock has no verified Basilisk V4 Pro route")
            serial = query(0, 0x82)
            if (not serial or not serial.isalnum() or len(set(serial.upper())) < 2
                    or serial.upper().startswith(b"UNKWN")
                    or serial.decode("ascii").casefold() == interface.serial.casefold()):
                raise TimeoutError("Dock did not identify its paired mouse")
            return serial

        serial = unit_serial()
        battery = query(7, 0x80)
        if battery is None or battery[0] != 0 or unit_serial() != serial:
            raise TimeoutError("Dock did not confirm its paired mouse battery")
        return [(f"{interface.key}:00e3:{serial.hex()}", "Razer Basilisk V4 Pro", "mouse",
                 round(battery[1] * 100 / 255), None, "razer")]


def logitech(interface, short_interface):
    output = []
    slot_limit = 6 if interface.pid in {0xC52B, 0xC532, 0xC548, 0xC54D} else 1
    with ExitStack() as stack:
        port = stack.enter_context(connect(interface))
        short = stack.enter_context(connect(short_interface)) if short_interface else None
        for slot in range(1, slot_limit + 1):
            try:
                client = queries.Hidpp(lambda frame, matches: port.packet(frame, matches, short), slot)
                reading = client.sample() if client.is_active() else None
            except TimeoutError:
                continue
            if reading:
                output.append((f"{interface.key}:{slot}", *reading, "logitech"))
    if not output:
        raise TimeoutError("No paired Logitech device returned a current battery reading")
    return output


def rog_omni(devices):
    control = devices[0xFF02]

    def ask(interface, query):
        frame = queries.rog_frame(query)
        with connect(interface) as port:
            return port.packet(frame, lambda reply: reply.startswith(queries.ROG_HEADERS[query]))

    result = []
    for pid in queries.rog_pairs(ask(control, "pairs")):
        if pid in queries.ROG_OMNI_KEYBOARDS:
            name, kind, page = queries.ROG_OMNI_KEYBOARDS[pid], "keyboard", 0xFF00
        elif pid in queries.ROG_OMNI_MICE:
            name, kind, page = queries.ROG_OMNI_MICE[pid], "mouse", 0xFF01
        else:
            continue
        interface = devices.get(page)
        if not interface:
            continue

        def read():
            level = queries.rog_level(ask(interface, kind), kind)
            return [(f"{control.key}:{pid:04x}", name, kind, *level, "rog")] if level else []

        result.extend(queries.read_receiver(f"ROG {pid:04x}", read, _failed))
    return result


def battery_reports(present):
    omni = defaultdict(dict)
    lightspeed = defaultdict(dict)

    def read(interface, label, query, *, single_device=False):
        for reading in queries.read_receiver(label, query, _failed):
            yield interface.path.casefold(), reading, single_device

    for interface in list(interfaces(present))[:256]:
        vid, pid, number = interface.vid, interface.pid, interface.number
        signature = interface.page, interface.usage, interface.input_size, interface.output_size
        if (vid == 0x046D and pid in queries.LOGITECH_RECEIVER_IDS
                and signature in {(0xFF00, 2, 20, 20), (0xFF00, 1, 7, 7)}):
            lightspeed[pid, interface.key][interface.usage] = interface
        elif (vid == 0x1532 and number == 3
              and signature == (0x000C, 1, 0, 0) and interface.feature_size == 91):
            if pid in queries.RAZER_VIPER:
                yield from read(interface, f"Razer {pid:04x}", lambda: razer_viper(interface))
            elif pid == queries.RAZER_DOCK:
                yield from read(interface, f"Razer {pid:04x}", lambda: razer_dock(interface), single_device=True)
        elif (vid == 0x0B05 and pid == queries.ROG_OMNI and number == 2 and interface.usage == 1
              and signature in {(0xFF02, 1, 64, 64), (0xFF01, 1, 64, 64), (0xFF00, 1, 64, 64)}):
            omni[interface.key][interface.page] = interface
    for (pid, _), group in lightspeed.items():
        if 2 in group:
            yield from read(group[2], f"Logitech {pid:04x}", lambda: logitech(group[2], group.get(1)))
    for group in omni.values():
        if 0xFF02 in group:
            yield from read(group[0xFF02], "ROG 1ace", lambda: rog_omni(group))
