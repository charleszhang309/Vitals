"""Read process working sets from one Windows system snapshot."""

import ctypes
from functools import lru_cache


SYSTEM_PROCESS_INFORMATION = 5
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
MAX_BUFFER_SIZE = 64 * 1024 * 1024
_buffer_size = 1024 * 1024


class UnicodeString(ctypes.Structure):
    _fields_ = [("Length", ctypes.c_uint16), ("MaximumLength", ctypes.c_uint16), ("Buffer", ctypes.c_void_p)]


class ProcessInformation(ctypes.Structure):
    # SYSTEM_PROCESS_INFORMATION prefix through WorkingSetSize. ULONG and LONG
    # are 32-bit even on 64-bit Windows, unlike pointers and SIZE_T.
    _fields_ = [
        ("NextEntryOffset", ctypes.c_uint32), ("NumberOfThreads", ctypes.c_uint32),
        ("WorkingSetPrivateSize", ctypes.c_int64), ("HardFaultCount", ctypes.c_uint32),
        ("NumberOfThreadsHighWatermark", ctypes.c_uint32), ("CycleTime", ctypes.c_uint64),
        ("CreateTime", ctypes.c_int64), ("UserTime", ctypes.c_int64), ("KernelTime", ctypes.c_int64),
        ("ImageName", UnicodeString), ("BasePriority", ctypes.c_int32),
        ("UniqueProcessId", ctypes.c_void_p), ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ("HandleCount", ctypes.c_uint32), ("SessionId", ctypes.c_uint32), ("UniqueProcessKey", ctypes.c_size_t),
        ("PeakVirtualSize", ctypes.c_size_t), ("VirtualSize", ctypes.c_size_t), ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
    ]


def parse_snapshot(buffer, length):
    if not 0 < length <= ctypes.sizeof(buffer):
        raise OSError("Invalid Windows process snapshot size")
    base = ctypes.addressof(buffer)
    entry_size = ctypes.sizeof(ProcessInformation)
    processes, offset = [], 0
    while offset + entry_size <= length:
        entry = ProcessInformation.from_buffer(buffer, offset)
        next_offset = entry.NextEntryOffset
        end = offset + next_offset if next_offset else length
        if not offset + entry_size <= end <= length or (next_offset and end + entry_size > length):
            raise OSError("Invalid Windows process snapshot entry")
        image = entry.ImageName
        if entry.UniqueProcessId and entry.WorkingSetSize and image.Buffer and image.Length:
            name_offset = image.Buffer - base
            if image.Length % 2 or not offset + entry_size <= name_offset <= end - image.Length:
                raise OSError("Invalid Windows process image name")
            name = buffer[name_offset:name_offset + image.Length].decode("utf-16-le", errors="replace")
            if name:
                processes.append({"pid": entry.UniqueProcessId, "name": name, "rss_bytes": entry.WorkingSetSize})
        if not next_offset:
            return processes
        offset = end
    raise OSError("Truncated Windows process snapshot")


@lru_cache(maxsize=1)
def query_system_information():
    query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
    query.argtypes = (ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32))
    query.restype = ctypes.c_int32
    return query


def process_snapshot():
    global _buffer_size
    query = query_system_information()
    size = _buffer_size
    while size <= MAX_BUFFER_SIZE:
        buffer, needed = ctypes.create_string_buffer(size), ctypes.c_uint32()
        status = query(SYSTEM_PROCESS_INFORMATION, buffer, size, ctypes.byref(needed)) & 0xFFFFFFFF
        if status == STATUS_INFO_LENGTH_MISMATCH:
            if size == MAX_BUFFER_SIZE or needed.value > MAX_BUFFER_SIZE:
                break
            size = min(MAX_BUFFER_SIZE, max(size * 2, needed.value + 65536))
            continue
        if status:
            raise OSError(f"NtQuerySystemInformation failed (0x{status:08X})")
        processes = parse_snapshot(buffer, needed.value)
        _buffer_size = max(_buffer_size, size)
        return processes
    raise OSError("Windows process snapshot exceeds the buffer limit")
