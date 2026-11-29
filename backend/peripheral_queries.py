"""Allowlisted battery protocol operations. No callers supply raw reports.

Protocol references: Logitech HID++ and Solaar's decoders, OpenRazer #2760,
TaskBarWidget's RazerDock-evidence.md, and G-Helper and HaloBattery for 0B05:1ACE.
"""

from functools import reduce
import logging
from operator import xor


logger = logging.getLogger(__name__)
LOGITECH = {0xC52B: 6, 0xC532: 6, 0xC548: 6, 0xC539: 1, 0xC53A: 1, 0xC53D: 1,
            0xC53F: 1, 0xC541: 1, 0xC545: 1, 0xC547: 1, 0xC54D: 6}
HIDPP_FEATURES = {0x0005: {0, 1, 2}, 0x1004: {1}, 0x1000: {0}, 0x1001: {0}}
HIDPP_BATTERIES = ((0x1004, 1), (0x1000, 0), (0x1001, 0))
RAZER_VIPER = {0x00E5, 0x00E6}
RAZER_DOCK = 0x00F1
RAZER_MOUSE_QUERIES = {(7, 0x80): 2, (7, 0x84): 2}
RAZER_DOCK_QUERIES = {(0, 0xBF): 31, (0, 0x82): 22, (7, 0x80): 2}
ROG_OMNI = 0x1ACE
ROG_MODELS = {
    0x1A85: ("ROG Azoth", "keyboard", 6), 0x1B42: ("ROG Azoth Extreme", "keyboard", 6),
    0x1C25: ("ROG Azoth X", "keyboard", 6), 0x1AB0: ("ROG Strix Scope II 96 Wireless", "keyboard", 6),
    0x1B7A: ("ROG Strix Scope II 96 RX Wireless", "keyboard", 6),
    0x1B06: ("ROG Falchion RX Low Profile", "keyboard", 11),
    0x1CF1: ("ROG Azoth Extreme SE", "keyboard", 6),
    0x1CEA: ("ROG Strix Morph 96 Wireless", "keyboard", 6),
    0x1A94: ("ROG Harpe Ace Aim Lab Edition", "mouse", 5), 0x1B65: ("ROG Harpe Ace Mini", "mouse", 5),
    0x1A72: ("ROG Gladius III Aimpoint", "mouse", 5), 0x1AD7: ("ROG Strix Impact III Wireless", "mouse", 5),
    0x1B1A: ("ROG Keris II Ace", "mouse", 5), 0x1B18: ("ROG Keris II Ace", "mouse", 5),
    0x1C0E: ("ROG Keris II Origin", "mouse", 5), 0x1B68: ("ROG Harpe Ace Extreme", "mouse", 5),
}
ROG_HEADERS = {"pairs": b"\x01\xa0", "keyboard": b"\x02\x12\x01", "mouse": b"\x03\x12\x07"}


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
        for feature, function in HIDPP_BATTERIES:
            level = logitech_battery(feature, self.feature(feature, function))
            if level is not None:
                break
        else:
            return None
        length = self.feature(0x0005, 0)
        if not length or not 1 <= length[0] <= 64:
            return None
        name = bytearray()
        while len(name) < length[0]:
            chunk = self.feature(0x0005, 1, len(name))
            if not chunk:
                return None
            name.extend(chunk[:length[0] - len(name)])
        model = name.decode("utf-8", errors="replace").strip("\0 ")
        if not model or "receiver" in model.casefold():
            return None
        device_type = self.feature(0x0005, 2)
        kind = {0: "keyboard", 2: "keyboard", 3: "mouse", 4: "mouse", 5: "mouse"}.get(device_type[0]) if device_type else None
        return model, kind, *level


def logitech_battery(feature, data):
    if not data or len(data) < 3:
        return None
    if feature == 0x1001:
        mv = int.from_bytes(data[:2], "big")
        if not 2500 <= mv <= 4500:
            return None
        # Li-ion estimate, using the measured HID++ discharge points documented by Solaar.
        points = [(3500, 0), (3671, 10), (3751, 30), (3811, 50), (3922, 70), (4067, 90), (4186, 100)]
        mv = max(points[0][0], min(mv, points[-1][0]))
        for (lo, start), (hi, end) in zip(points, points[1:]):
            if lo <= mv <= hi:
                return round(start + (mv - lo) * (end - start) / (hi - lo)), bool(data[2] & 0x80)
    if feature not in {0x1000, 0x1004} or data[0] > 100 or data[2] > 6:
        return None
    level = data[0]
    if feature == 0x1004 and level == 0 and data[1]:
        level = {1: 5, 2: 20, 4: 60, 8: 100}.get(data[1], 0)
    return level, data[2] in {1, 2, 3, 4}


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
    for offset in range(5, 29, 4):
        pid = int.from_bytes(reply[offset:offset + 2], "little")
        if not pid:
            return
        yield pid


def rog_level(reply, kind, battery_byte=5):
    if kind not in {"mouse", "keyboard"} or len(reply) != 64 or not reply.startswith(ROG_HEADERS[kind]):
        return None
    level, charging = reply[battery_byte], reply[10 if kind == "mouse" else 9]
    if level <= 100 and (level or charging):
        return level, bool(charging)
