"""Small Core Audio HAL adapter for output volume and hardware mute controls."""

import ctypes as C
from itertools import chain
import logging
from threading import Lock

from .scene_clock import SceneCommandRejected

logger = logging.getLogger(__name__)
VOLUME_SELECTORS = ("volm", "vmvc")
PARTIAL_AUDIO_WRITE = "partial_audio_write"
AUDIO_DEVICE_CHANGED = "audio_device_changed"


def fourcc(value):
    return int.from_bytes(value.encode("ascii"), "big")


class PropertyAddress(C.Structure):
    _fields_ = [("selector", C.c_uint32), ("scope", C.c_uint32), ("element", C.c_uint32)]


class AudioPropertyError(RuntimeError):
    pass


ListenerProc = C.CFUNCTYPE(C.c_int32, C.c_uint32, C.c_uint32, C.POINTER(PropertyAddress), C.c_void_p)
# A driver can reject removal after unplug. HAL may still reference the C trampoline.
_retired_callbacks = set()
_write_lock = Lock()


def audio_properties(audio, device, scope, selectors, kind):
    for selector in selectors:
        for elements in ((0,), (1, 2)):
            available = {}
            for element in elements:
                try:
                    available[element] = audio.read(device, selector, scope, kind(), element)
                except AudioPropertyError:
                    continue
            if available:
                yield selector, available


class CoreAudio:
    def __init__(self):
        library = C.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        self.get = library.AudioObjectGetPropertyData
        self.get.argtypes = [C.c_uint32, C.POINTER(PropertyAddress), C.c_uint32, C.c_void_p,
                             C.POINTER(C.c_uint32), C.c_void_p]
        self.get.restype = C.c_int32
        self.set = library.AudioObjectSetPropertyData
        self.set.argtypes = [C.c_uint32, C.POINTER(PropertyAddress), C.c_uint32, C.c_void_p,
                             C.c_uint32, C.c_void_p]
        self.set.restype = C.c_int32
        self.is_settable = library.AudioObjectIsPropertySettable
        self.is_settable.argtypes = [C.c_uint32, C.POINTER(PropertyAddress), C.POINTER(C.c_ubyte)]
        self.is_settable.restype = C.c_int32
        self.add_listener = library.AudioObjectAddPropertyListener
        self.remove_listener = library.AudioObjectRemovePropertyListener
        for fn in (self.add_listener, self.remove_listener):
            fn.argtypes = [C.c_uint32, C.POINTER(PropertyAddress), ListenerProc, C.c_void_p]
            fn.restype = C.c_int32

    def read(self, device, selector, scope, value, element=0):
        address = PropertyAddress(fourcc(selector), fourcc(scope), element)
        size = C.c_uint32(C.sizeof(value))
        status = self.get(device, C.byref(address), 0, None, C.byref(size), C.byref(value))
        if status != 0:
            raise AudioPropertyError(f"Core Audio 读取 {selector} 失败（{status}）")
        return value.value

    def write(self, device, selector, value, *, scope="outp", element=0):
        address = PropertyAddress(fourcc(selector), fourcc(scope), element)
        status = self.set(device, C.byref(address), 0, None, C.sizeof(value), C.byref(value))
        if status != 0:
            raise AudioPropertyError(f"Core Audio 设置 {selector} 失败（{status}）")

    def volume(self, *, percent=None, muted=None):
        with _write_lock:
            device = self.read(1, "dOut", "glob", C.c_uint32())
            if percent is not None:
                self.write(device, "vmvc", C.c_float(percent / 100))
            if muted is not None:
                self.write(device, "mute", C.c_uint32(muted))
            level = self.read(device, "vmvc", "outp", C.c_float())
            is_muted = self.read(device, "mute", "outp", C.c_uint32())
            return {"percent": round(level * 100), "muted": bool(is_muted)}

    def default_devices(self):
        devices = []
        for selector in ("dOut", "dIn "):
            try:
                devices.append(self.read(1, selector, "glob", C.c_uint32()))
            except AudioPropertyError:
                devices.append(None)
        return tuple(devices)

    def input_mute(self, *, muted=None, device=None):
        with _write_lock:
            return self._input_mute(muted, device)

    def _input_mute(self, muted, device=None):
        if device is None:
            device = self.read(1, "dIn ", "glob", C.c_uint32())
        address = PropertyAddress(fourcc("mute"), fourcc("inpt"), 0)
        settable = C.c_ubyte()
        if self.is_settable(device, C.byref(address), C.byref(settable)) != 0 or not settable.value:
            raise AudioPropertyError("当前输入设备不支持麦克风静音控制")
        if muted is not None:
            self.write(device, "mute", C.c_uint32(muted), scope="inpt")
        current = bool(self.read(device, "mute", "inpt", C.c_uint32()))
        if muted is not None and current != muted:
            raise AudioPropertyError("系统未确认麦克风静音状态")
        return current

    def property_settable(self, device, selector, scope, element):
        address = PropertyAddress(fourcc(selector), fourcc(scope), element)
        settable = C.c_ubyte()
        return self.is_settable(device, C.byref(address), C.byref(settable)) == 0 and bool(settable.value)

    def scene_audio(self, field, *, expected=None, value=None, check_fresh=None):
        is_input = field.startswith("input_")
        scope = "inpt" if is_input else "outp"
        default = "dIn " if is_input else "dOut"
        muted = field.endswith("muted")
        selectors, kind = (("mute",), C.c_uint32) if muted else (VOLUME_SELECTORS, C.c_float)
        normalize = bool if muted else lambda level: round(100 * level)
        with _write_lock:
            device = self.read(1, default, "glob", C.c_uint32())
            if not device:
                return AUDIO_DEVICE_CHANGED if expected is not None else None
            identity = f"coreaudio:{device}"
            if expected is not None and expected["identity"] != identity:
                return AUDIO_DEVICE_CHANGED

            properties = audio_properties(self, device, scope, selectors, kind)
            first = next(properties, None)
            if first is None:
                raise AudioPropertyError("Default audio device has no observable scene control")
            for selector, values in chain((first,), properties):
                if all(self.property_settable(device, selector, scope, el) for el in values):
                    break
            else:
                if expected is not None:
                    raise AudioPropertyError("Default audio device has no writable scene control")
                selector, values = first

            def reading(levels):
                if 0 in levels:
                    return normalize(levels[0])
                return {str(element): normalize(level) for element, level in levels.items()}

            def read_value():
                return reading({el: self.read(device, selector, scope, kind(), el) for el in values})

            observed = reading(values)
            partial = False
            if expected is not None:
                if observed != expected["value"]:
                    return None
                if isinstance(value, dict) and (not isinstance(observed, dict) or value.keys() != observed.keys()):
                    raise ValueError("Scene audio channels changed")
                if self.read(1, default, "glob", C.c_uint32()) != device:
                    return AUDIO_DEVICE_CHANGED
                if read_value() != expected["value"]:
                    return None
                for index, element in enumerate(values):
                    level = value[str(element)] if isinstance(value, dict) else value
                    native_value = kind(level if muted else level / 100)
                    try:
                        if check_fresh is not None:
                            check_fresh()
                        self.write(device, selector, native_value, scope=scope, element=element)
                    except (AudioPropertyError, SceneCommandRejected):
                        if index == 0:
                            raise
                        logger.warning("Scene audio applied to only some channels on %s", identity)
                        partial = True
                        break
                observed = read_value()
            result = {"identity": identity, "value": observed}
            if partial:
                result["partial"] = True
            return result


class OutputListener:
    """The HAL thread only signals. Registration and reads run on the sampler's lock."""

    def __init__(self, audio, changed):
        self.audio = audio
        self.device = None
        self.properties = {}
        self.registrations = []
        self.closed = False

        def notify(device, count, addresses, context):
            if not self.closed:
                changed()
            return 0

        self.callback = ListenerProc(notify)

    def _add(self, device, selector, scope, element):
        address = PropertyAddress(fourcc(selector), fourcc(scope), element)
        if self.audio.add_listener(device, C.byref(address), self.callback, None):
            raise AudioPropertyError("CoreAudio listener unavailable for " + selector)
        self.registrations.append((device, address))

    def _remove(self, keep):
        while len(self.registrations) > keep:
            device, address = self.registrations.pop()
            if self.audio.remove_listener(device, C.byref(address), self.callback, None):
                _retired_callbacks.add(self)

    def close(self):
        self.closed = True
        self._remove(0)

    def _bind(self, device, selectors, kind):
        reading = next(audio_properties(self.audio, device, "outp", selectors, kind), None)
        if reading is not None:
            selector, available = reading
            for element in available:
                self._add(device, selector, "outp", element)
            return selector, list(available), kind

    def snapshot(self):
        if not self.registrations:
            self._add(1, "dOut", "glob", 0)
        device = self.audio.read(1, "dOut", "glob", C.c_uint32())
        if device != self.device:
            self._remove(1)
            self.device = None
            level = self._bind(device, VOLUME_SELECTORS, C.c_float)
            mute = self._bind(device, ("mute",), C.c_uint32)
            if not level or not mute:
                raise AudioPropertyError("Default output lacks observable volume or mute")
            self.properties = {"percent": level, "muted": mute}
            self.device = device
        result = {}
        for field, (selector, elements, kind) in self.properties.items():
            values = [self.audio.read(device, selector, "outp", kind(), el) for el in elements]
            result[field] = round(100 * sum(values) / len(values)) if field == "percent" else all(values)
        return result

