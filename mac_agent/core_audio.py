"""Small Core Audio HAL adapter for output volume and hardware mute controls."""

import ctypes as C


def fourcc(value):
    return int.from_bytes(value.encode("ascii"), "big")


class PropertyAddress(C.Structure):
    _fields_ = [("selector", C.c_uint32), ("scope", C.c_uint32), ("element", C.c_uint32)]


class AudioPropertyError(RuntimeError):
    pass


ListenerProc = C.CFUNCTYPE(C.c_int32, C.c_uint32, C.c_uint32, C.POINTER(PropertyAddress), C.c_void_p)
# A driver can reject removal after unplug. HAL may still reference the C trampoline.
_retired_callbacks = set()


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

    def write(self, device, selector, value, *, scope="outp"):
        address = PropertyAddress(fourcc(selector), fourcc(scope), 0)
        status = self.set(device, C.byref(address), 0, None, C.sizeof(value), C.byref(value))
        if status != 0:
            raise AudioPropertyError(f"Core Audio 设置 {selector} 失败（{status}）")

    def volume(self, *, percent=None, muted=None):
        device = self.read(1, "dOut", "glob", C.c_uint32())
        if percent is not None:
            self.write(device, "vmvc", C.c_float(percent / 100))
        if muted is not None:
            self.write(device, "mute", C.c_uint32(muted))
        level = self.read(device, "vmvc", "outp", C.c_float())
        is_muted = self.read(device, "mute", "outp", C.c_uint32())
        return {"percent": round(level * 100), "muted": bool(is_muted)}

    def default_devices(self):
        return tuple(self.read(1, selector, "glob", C.c_uint32()) for selector in ("dOut", "dIn "))

    def input_mute(self, *, muted=None):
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

    def _bind(self, device, selector, kind):
        for elements in ((0,), (1, 2)):
            available = []
            for element in elements:
                try:
                    self.audio.read(device, selector, "outp", kind(), element)
                except AudioPropertyError:
                    continue
                self._add(device, selector, "outp", element)
                available.append(element)
            if available:
                return selector, available, kind

    def snapshot(self):
        if not self.registrations:
            self._add(1, "dOut", "glob", 0)
        device = self.audio.read(1, "dOut", "glob", C.c_uint32())
        if device != self.device:
            self._remove(1)
            self.device = None
            level = self._bind(device, "volm", C.c_float) or self._bind(device, "vmvc", C.c_float)
            mute = self._bind(device, "mute", C.c_uint32)
            if not level or not mute:
                raise AudioPropertyError("Default output lacks observable volume or mute")
            self.properties = {"percent": level, "muted": mute}
            self.device = device
        result = {}
        for field, (selector, elements, kind) in self.properties.items():
            values = [self.audio.read(device, selector, "outp", kind(), el) for el in elements]
            result[field] = round(100 * sum(values) / len(values)) if field == "percent" else all(values)
        return result
