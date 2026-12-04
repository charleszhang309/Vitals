"""Suspend-inclusive time shared by scene deadline checks and JXA."""

import ctypes
import sys
from time import monotonic


class SceneCommandRejected(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


JXA_EXPIRY = """
function expiry(args) {
    let remaining = () => Infinity;
    if (args.length) {
        ObjC.bindFunction("mach_continuous_time", ["unsigned long long", []]);
        const [remainingMs, issuedMs, millisecondsPerTick] = args.map(Number);
        const now = () => Number($.mach_continuous_time()) * millisecondsPerTick;
        const started = now();
        const budget = remainingMs - Math.max(0, started - issuedMs);
        remaining = () => budget - (now() - started);
    }
    const expired = () => !(remaining() > 0);
    expired.remaining = remaining;
    return expired;
}
"""


if sys.platform == "darwin":
    class TimebaseInfo(ctypes.Structure):
        _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]

    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    timebase_info = lib.mach_timebase_info
    timebase_info.argtypes = [ctypes.POINTER(TimebaseInfo)]
    timebase_info.restype = ctypes.c_int
    info = TimebaseInfo()
    if timebase_info(ctypes.byref(info)) or not info.numer or not info.denom:
        raise RuntimeError("Could not read the Mach timebase")
    milliseconds_per_tick = info.numer / info.denom / 1_000_000

    continuous_ticks = lib.mach_continuous_time
    continuous_ticks.argtypes = []
    continuous_ticks.restype = ctypes.c_uint64

    def scene_now():
        return continuous_ticks() * milliseconds_per_tick / 1000
else:
    scene_now = monotonic
    milliseconds_per_tick = 0.000001


def script_budget(check_fresh):
    if check_fresh is None:
        return ()
    # Use the same Mach clock on both sides so interpreter startup also consumes the budget.
    started_ms = scene_now() * 1000
    remaining = check_fresh()
    return str(int(remaining * 1000)), str(started_ms), str(milliseconds_per_tick)
