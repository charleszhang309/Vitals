"""Allowlisted battery protocol operations. No callers supply raw reports.

Protocol facts documented by Logitech, Solaar and OpenLogi: HID++ feature indices,
device name fragments (0x0005), battery status fields (0x1000/0x1004), and voltage
and power flags (0x1001).
Protocol facts documented by OpenRazer issue #2760: Viper V4 Pro GET commands
07/80 and 07/84, transaction ID, response fields and checksum.
Protocol facts documented by G-Helper and HaloBattery: OMNI pair record layout
and battery report IDs and offsets. Model IDs below come from hardware reports.
TaskBarWidget's RazerDock-evidence.md documents the Dock V2 Pro wire captures
and the paired Basilisk V4 Pro identity checks used here.
"""

from functools import reduce
import logging
from operator import xor
from struct import Struct


logger = logging.getLogger(__name__)
# USB device IDs from OpenLogi's receiver notes and USB hardware inventories.
LOGITECH_RECEIVER_IDS = frozenset({0xC52B, 0xC532, 0xC539, 0xC53A, 0xC53D, 0xC53F,
                                  0xC541, 0xC545, 0xC547, 0xC548, 0xC54D})
HIDPP_FEATURES = {0x0005: {0, 1, 2}, 0x1004: {0, 1}, 0x1000: {0}, 0x1001: {0}}
HIDPP_BATTERIES = ((0x1004, 1), (0x1000, 0), (0x1001, 0))
RAZER_VIPER = {0x00E5, 0x00E6}
RAZER_DOCK = 0x00F1
RAZER_MOUSE_QUERIES = {(7, 0x80): 2, (7, 0x84): 2}
RAZER_DOCK_QUERIES = {(0, 0xBF): 31, (0, 0x82): 22, (7, 0x80): 2}
ROG_OMNI = 0x1ACE
ROG_OMNI_KEYBOARDS = {
    0x1A85: "ROG Azoth",  # HaloBattery hardware report #231.
    0x1C25: "ROG Azoth X",  # HaloBattery hardware report #269.
    0x1CEA: "ROG Strix Morph 96 Wireless",  # HaloBattery hardware report #340.
    0x1CF1: "ROG Azoth Extreme SE",  # Vitals Windows hardware capture.
}
ROG_OMNI_MICE = {0x1B18: "ROG Keris II Ace", 0x1B1A: "ROG Keris II Ace"}  # HaloBattery #231.
ROG_HEADERS = {"pairs": b"\x01\xa0", "keyboard": b"\x02\x12\x01", "mouse": b"\x03\x12\x07"}
ROG_PAIR_RECORD = Struct("<H2x")


def read_receiver(identity, read, reported):
    try:
        return read()
    except (OSError, TimeoutError) as error:
        if identity not in reported:
            reported.add(identity)
            logger.info("Peripheral battery query skipped (%s): %s", identity, type(error).__name__)
        return []


class Hidpp:
    def __init__(self, exchange, slot):
        if type(slot) is not int or not 1 <= slot <= 6:
            raise ValueError("Invalid HID++ paired slot")
        self.exchange = exchange
        self.slot = slot
        self.indexes = {}
        self.software_id = 8

    def _get(self, index, function, data):
        self.software_id = self.software_id % 15 + 1
        address = bytes((index, (function << 4) | self.software_id))
        frame = (bytes((0x11, self.slot)) + address + data).ljust(20, b"\0")

        def matches(reply):
            return (len(reply) in {7, 20} and reply[0] in {0x10, 0x11} and reply[1:4] == frame[1:4]
                    or len(reply) >= 6 and reply[1] == self.slot
                    and (reply[0], reply[2]) in {(0x10, 0x8F), (0x11, 0xFF)} and reply[3:5] == address)

        reply = self.exchange(frame, matches)
        if reply[2:4] == address:
            return reply[4:]
        if reply[5] in {4, 8, 9}:
            raise TimeoutError("HID++ paired device is unavailable")
        return None

    def is_active(self):
        return self._get(0, 1, b"\0\0\xA7") is not None

    def feature(self, feature, function, offset=None):
        if (function not in HIDPP_FEATURES.get(feature, ()) or
                (offset is not None and (feature, function) != (0x0005, 1)) or
                ((feature, function) == (0x0005, 1) and (type(offset) is not int or not 0 <= offset < 64))):
            raise ValueError("HID++ operation is outside the battery query allowlist")
        if feature not in self.indexes:
            reply = self._get(0, 0, feature.to_bytes(2, "big"))
            self.indexes[feature] = reply[0] if reply and 0 < reply[0] < 0xFF else None
        index = self.indexes[feature]
        return self._get(index, function, bytes((offset,)) if offset is not None else b"") if index else None

    def sample(self):
        reading = None
        for feature, function in HIDPP_BATTERIES:
            data = self.feature(feature, function)
            has_gauge = False
            if feature == 0x1004 and data and data[0] == 0:
                capabilities = self.feature(0x1004, 0)
                has_gauge = bool(capabilities and len(capabilities) >= 2 and capabilities[1] & 0x02)
            candidate = logitech_battery(feature, data, has_gauge=has_gauge)
            if candidate is None:
                continue
            if candidate[0] is not None:
                reading = candidate
                break
            if reading is None:
                reading = candidate
        if reading is None:
            return None
        model = self.device_name()
        if model is None:
            return None
        device_type = self.feature(0x0005, 2)
        kind = {0: "keyboard", 2: "keyboard", 3: "mouse", 4: "mouse", 5: "mouse"}.get(device_type[0]) if device_type else None
        return model, kind, *reading

    def device_name(self):
        header = self.feature(0x0005, 0)
        if not header or not 1 <= header[0] <= 64:
            return None
        first = self.feature(0x0005, 1, 0)
        if not first:
            return None
        size, stride = header[0], len(first)
        name = bytearray(size)
        name[:min(size, stride)] = first[:size]
        for start in range(stride, size, stride):
            needed = min(stride, size - start)
            fragment = self.feature(0x0005, 1, start)
            if fragment is None or len(fragment) < needed:
                return None
            name[start:start + needed] = fragment[:needed]
        model = name.decode("utf-8", errors="replace").strip("\0 ")
        return model if model and "receiver" not in model.casefold() else None


def logitech_battery(feature, data, *, has_gauge=False):
    if not data or len(data) < 3:
        return None
    if feature == 0x1001:
        mv = int.from_bytes(data[:2], "big")
        if not 2500 <= mv <= 4500:
            return None
        # Voltage alone does not provide a percentage. Bit 7 indicates external power.
        flags = data[2]
        if not flags & 0x80:
            return None, False
        charge_state = flags & 0x07
        return None, charge_state == 0 if charge_state <= 2 else None
    if feature not in {0x1000, 0x1004} or data[0] > 100 or data[2] > 7:
        return None
    status = data[2]
    reported_zero = has_gauge if feature == 0x1004 else status == 0
    percentage = data[0] if data[0] or reported_zero else None
    return percentage, status in {1, 2, 4} if status <= 4 else None


def razer_frame(group, command, *, dock=False):
    allowlist = RAZER_DOCK_QUERIES if dock else RAZER_MOUSE_QUERIES
    size = allowlist.get((group, command))
    if size is None:
        raise ValueError("Razer operation is outside the battery query allowlist")
    # The Windows HID report includes a zero report ID before the 90-byte payload.
    frame = bytearray(91)
    frame[2] = 0x1F
    frame[6:9] = bytes((size, group, command))
    frame[89] = reduce(xor, frame[3:89], 0)
    return bytes(frame)


def razer_value(reply, command):
    if (len(reply) == 91 and reply[:3] == b"\0\x02\x1f" and reply[7:9] == bytes((7, command))
            and reduce(xor, reply[3:89], 0) == reply[89]):
        return reply[10]
    return None


def razer_dock_payload(reply, group, command):
    size = RAZER_DOCK_QUERIES.get((group, command))
    if size is None or len(reply) != 91 or reply[90] != 0:
        return None
    if reply[:9] != bytes((0, 2, 0x1F, 0, 0, 0, size, group, command)):
        return None
    # This dock can reuse padding for RGB traffic. The serial occupies 15 bytes
    # even though its command declares 22. The meaningful bytes still have a CRC.
    end = 9 + (15 if (group, command) == (0, 0x82) else size)
    if reduce(xor, reply[3:end], 0) == reply[89]:
        return reply[9:end]
    return None


def rog_frame(query):
    if query not in ROG_HEADERS:
        raise ValueError("ROG operation is outside the battery query allowlist")
    return ROG_HEADERS[query].ljust(64, b"\0")


def rog_pairs(reply):
    if len(reply) != 64 or not reply.startswith(ROG_HEADERS["pairs"]):
        return
    for pid, in ROG_PAIR_RECORD.iter_unpack(reply[5:29]):
        if not pid:
            return
        yield pid


def rog_level(reply, kind):
    if kind not in {"mouse", "keyboard"} or len(reply) != 64 or not reply.startswith(ROG_HEADERS[kind]):
        return None
    level, charging = (reply[5], reply[10]) if kind == "mouse" else (reply[6], reply[9])
    if level <= 100 and (level or charging):
        return level, bool(charging)
