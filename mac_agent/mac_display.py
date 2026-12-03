"""Control displays whose hardware brightness has passed a write/read probe."""

from collections import Counter
import ctypes as C
from dataclasses import dataclass
from functools import lru_cache, partial
import os
import platform
import re
from subprocess import SubprocessError
from threading import Lock
from time import monotonic, sleep
from typing import Callable

from .native import native
from .scene_clock import SceneCommandRejected

DISPLAY_LIMIT = 32
DDC_PATHS = ("/opt/homebrew/bin/m1ddc", "/usr/local/bin/m1ddc")
PROBE_INTERVAL = 60
NATIVE_FAILURES = (AttributeError, OSError, RuntimeError, SubprocessError, ValueError)
DISPLAY_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = result
    return function


class CoreGraphicsDisplays:
    def __init__(self):
        graphics = C.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        colorsync = C.CDLL("/System/Library/Frameworks/ColorSync.framework/ColorSync")
        foundation = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        number = C.c_uint32
        pointer = C.c_void_p
        self.active = _bind(graphics, "CGGetActiveDisplayList", C.c_int32,
                            number, C.POINTER(number), C.POINTER(number))
        self.builtin = _bind(graphics, "CGDisplayIsBuiltin", number, number)
        self.asleep = _bind(graphics, "CGDisplayIsAsleep", number, number)
        self.create_uuid = _bind(colorsync, "CGDisplayCreateUUIDFromDisplayID", pointer, number)
        self.create_string = _bind(foundation, "CFUUIDCreateString", pointer, pointer, pointer)
        self.read_string = _bind(foundation, "CFStringGetCString", C.c_bool,
                                 pointer, C.POINTER(C.c_char), C.c_long, number)
        self.release = _bind(foundation, "CFRelease", None, pointer)

    def uuid(self, number):
        identifier = self.create_uuid(number)
        if not identifier:
            return None
        try:
            value = self.create_string(None, identifier)
            if not value:
                return None
            try:
                buffer = C.create_string_buffer(37)
                if self.read_string(value, buffer, len(buffer), 0x0600):  # kCFStringEncodingASCII
                    return buffer.value.decode("ascii")
            finally:
                self.release(value)
        finally:
            self.release(identifier)

    def topology(self):
        displays = (C.c_uint32 * DISPLAY_LIMIT)()
        count = C.c_uint32()
        if self.active(len(displays), displays, C.byref(count)) != 0:
            raise RuntimeError("无法读取当前显示器列表")
        result = []
        for number in displays[:count.value]:
            if not self.asleep(number) and (identifier := self.uuid(number)):
                result.append((number, identifier, bool(self.builtin(number))))
        return tuple(sorted(result, key=lambda display: (not display[2], display[0])))


@lru_cache(maxsize=1)
def _core_graphics():
    return CoreGraphicsDisplays()


def _display_topology():
    return _core_graphics().topology()


class DisplayServices:
    def __init__(self):
        services = C.CDLL("/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices")
        self.get = _bind(services, "DisplayServicesGetBrightness",
                         C.c_int32, C.c_uint32, C.POINTER(C.c_float))
        self.set = _bind(services, "DisplayServicesSetBrightness", C.c_int32, C.c_uint32, C.c_float)

    def read(self, number):
        value = C.c_float()
        if self.get(number, C.byref(value)) != 0:
            raise RuntimeError("无法读取内建显示器亮度")
        return value.value

    def write(self, number, value):
        if self.set(number, value) != 0:
            raise RuntimeError("无法设置内建显示器亮度")


@lru_cache(maxsize=1)
def _display_services():
    return DisplayServices()


def _ddc_tool():
    if platform.machine() != "arm64":
        return None
    return next((path for path in DDC_PATHS if os.path.isfile(path) and os.access(path, os.X_OK)), None)


class DDC:
    def __init__(self, tool, identifier):
        self.args = (tool, "display", f"uuid={identifier}")

    def _number(self, command):
        output = native(*self.args, command, "luminance", timeout=2).strip()
        if not re.fullmatch(r"[0-9]{1,5}", output) or int(output) > 65535:
            raise RuntimeError("显示器未返回有效的 DDC 亮度")
        return int(output)

    def maximum(self):
        maximum = self._number("max")
        if maximum == 0:
            raise RuntimeError("显示器未返回有效的 DDC 亮度上限")
        return maximum

    def read(self):
        return self._number("get")

    def write(self, value):
        output = native(*self.args, "set", "luminance", str(value), timeout=2).strip()
        if output != f"Writing {value}":
            raise RuntimeError("显示器未确认 DDC 亮度指令")


@dataclass(frozen=True)
class BrightnessOutput:
    name: str
    kind: str
    read_level: Callable[[], int | float]
    write_level: Callable[[int | float], None]
    maximum: int | float

    def read(self):
        level = self.read_level()
        if not 0 <= level <= self.maximum:
            raise RuntimeError("显示器返回的亮度超出范围")
        return level

    def percent(self, level):
        return round(level / self.maximum * 100)

    def confirm(self, expected, *, exact):
        # Some displays update their reported brightness after the write completes.
        for delay in (0, 0.08, 0.15):
            if delay:
                sleep(delay)
            level = self.read()
            if level == expected or (not exact and abs(level - expected) <= 0.004):
                return level
        raise RuntimeError("显示器未回报已设置的亮度")

    def probe(self, *, check_fresh=None):
        original = self.read()
        if check_fresh is not None:
            check_fresh()
        try:
            self.write_level(original)
            self.confirm(original, exact=True)
        except NATIVE_FAILURES:
            # Retry the original raw value in case a failed probe modified the panel.
            if check_fresh is not None:
                check_fresh()
            try:
                self.write_level(original)
                self.confirm(original, exact=True)
            except NATIVE_FAILURES:
                pass
            raise

    def change(self, mode, value, *, check_fresh=None):
        current = self.read()
        percent = value if mode == "set" else min(100, max(0, self.percent(current) + value))
        if mode == "step" and value == 0:
            return current
        target = self.maximum * percent / 100
        quantized = self.kind == "external"
        if quantized:
            target = round(target)
        if current == target:
            return current
        if check_fresh is not None:
            check_fresh()
        self.write_level(target)
        return self.confirm(target, exact=quantized)


def _output(number, identifier, builtin, tool):
    if builtin:
        services = _display_services()
        return BrightnessOutput("内建显示器", "internal", partial(services.read, number),
                                partial(services.write, number), 1.0)
    adapter = DDC(tool, identifier)
    return BrightnessOutput(f"外接显示器 {number}", "external", adapter.read, adapter.write, adapter.maximum())


class Brightness:
    def __init__(self):
        self.lock = Lock()
        self.topology = None
        self.outputs = {}
        self.probe_after = 0.0

    def _refresh(self, *, check_fresh=None):
        try:
            topology = _display_topology()
        except NATIVE_FAILURES:
            self.topology = None
            self.outputs = {}
            return

        if topology == self.topology and monotonic() < self.probe_after:
            return

        outputs = {}
        tool = _ddc_tool() if any(not builtin for _, _, builtin in topology) else None
        counts = Counter(identifier for _, identifier, _ in topology)
        for number, identifier, builtin in topology:
            if counts[identifier] != 1 or not (builtin or tool):
                continue
            try:
                output = _output(number, identifier, builtin, tool)
                output.probe(check_fresh=check_fresh)
            except SceneCommandRejected:
                raise
            except NATIVE_FAILURES:
                continue
            outputs[identifier] = output
        self.topology = topology
        self.outputs = outputs
        self.probe_after = monotonic() + PROBE_INTERVAL

    def available(self):
        with self.lock:
            self._refresh()
            return bool(self.outputs)

    def _read_outputs(self, changed_id=None, changed_level=None):
        displays = []
        for identifier, output in list(self.outputs.items()):
            try:
                level = changed_level if identifier == changed_id else output.read()
            except NATIVE_FAILURES:
                del self.outputs[identifier]
                continue
            displays.append({"id": identifier, "name": output.name, "kind": output.kind,
                             "percent": output.percent(level)})
        return {"displays": displays}

    def read(self):
        with self.lock:
            self._refresh()
            return self._read_outputs()

    def change(self, payload, *, check_fresh=None):
        if not isinstance(payload, dict) or payload.keys() != {"display", "mode", "value"}:
            raise ValueError("亮度指令参数无效")
        identifier, mode, value = payload["display"], payload["mode"], payload["value"]
        if not isinstance(identifier, str) or not DISPLAY_ID.fullmatch(identifier):
            raise ValueError("亮度指令中的显示器标识无效")
        if mode not in ("set", "step") or type(value) is not int or not -100 <= value <= 100:
            raise ValueError("亮度调节方式或数值无效")
        if mode == "set" and value < 0:
            raise ValueError("亮度百分比必须为 0 到 100")

        with self.lock:
            self._refresh(check_fresh=check_fresh)
            output = self.outputs.get(identifier)
            if output is None:
                raise RuntimeError("找不到可调节亮度的显示器")
            try:
                level = output.change(mode, value, check_fresh=check_fresh)
            except SceneCommandRejected:
                raise
            except NATIVE_FAILURES as exc:
                del self.outputs[identifier]
                raise RuntimeError("无法确认屏幕亮度已设置") from exc
            return self._read_outputs(changed_id=identifier, changed_level=level)


_brightness = Brightness()


def brightness_available():
    return _brightness.available()


def read_brightness():
    return _brightness.read()


def change_brightness(payload, *, check_fresh=None):
    return _brightness.change(payload, check_fresh=check_fresh)
