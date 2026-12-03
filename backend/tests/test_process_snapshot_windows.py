import ctypes
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend import monitor, process_snapshot_windows as windows


def fill_snapshot(buffer, rows):
    header_size = ctypes.sizeof(windows.ProcessInformation)
    stride = header_size + 64
    for index, (pid, name, rss) in enumerate(rows):
        offset = index * stride
        entry = windows.ProcessInformation.from_buffer(buffer, offset)
        entry.NextEntryOffset = stride if index + 1 < len(rows) else 0
        entry.UniqueProcessId = pid
        entry.WorkingSetSize = rss
        encoded = name.encode("utf-16-le")
        buffer[offset + header_size:offset + header_size + len(encoded)] = encoded
        entry.ImageName.Buffer = ctypes.addressof(buffer) + offset + header_size
        entry.ImageName.Length = entry.ImageName.MaximumLength = len(encoded)
    return len(rows) * stride


def test_snapshot_grows_once_and_filters_and_sorts(monkeypatch):
    rows = [(0, "idle", 1000), (1, "", 1000), (2, "zero", 0), (42, "中文.exe", 300),
            (39, "tied.exe", 300), (3, "low.exe", 80), (4, "lower.exe", 40),
            (22, "largest.exe", 900), (5, "lowest.exe", 20)]
    calls = []

    def query(kind, buffer, size, needed):
        assert kind == 5
        calls.append(size)
        if size == 256:
            needed._obj.value = 4096
            return ctypes.c_int32(windows.STATUS_INFO_LENGTH_MISMATCH).value
        needed._obj.value = fill_snapshot(buffer, rows)
        return 0

    monkeypatch.setattr(windows, "_buffer_size", 256)
    monkeypatch.setattr(windows, "query_system_information", lambda: query)
    monkeypatch.setattr(monitor, "sys", SimpleNamespace(platform="win32"))
    fallback = Mock(side_effect=AssertionError("unexpected psutil scan"))
    monkeypatch.setattr(monitor.psutil, "process_iter", fallback)

    expected = [{"pid": pid, "name": name, "rss_bytes": rss} for pid, name, rss in
                (rows[7], rows[4], rows[3], rows[5], rows[6])]
    assert monitor.top_memory_processes() == expected
    assert monitor.top_memory_processes() == expected
    assert len(calls) == 3 and calls[0] < calls[1] == calls[2]


@pytest.mark.parametrize("reported", [168 * 1024, 256 * 1024])
def test_snapshot_clamps_last_retry_to_cap(monkeypatch, reported):
    cached, cap = 160 * 1024, 256 * 1024
    calls = []

    def query(_kind, buffer, size, needed):
        calls.append(size)
        if size < cap:
            needed._obj.value = reported
            return windows.STATUS_INFO_LENGTH_MISMATCH
        needed._obj.value = fill_snapshot(buffer, [(12, "example.exe", 1024)])
        return 0

    monkeypatch.setattr(windows, "_buffer_size", cached)
    monkeypatch.setattr(windows, "MAX_BUFFER_SIZE", cap)
    monkeypatch.setattr(windows, "query_system_information", lambda: query)
    assert windows.process_snapshot() == [{"pid": 12, "name": "example.exe", "rss_bytes": 1024}]
    assert calls == [cached, cap]
    assert windows._buffer_size == cap


@pytest.mark.parametrize("failure", [OSError, ctypes.ArgumentError])
def test_windows_snapshot_failure_falls_back_and_logs_once(monkeypatch, caplog, failure):
    monkeypatch.setattr(monitor, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(monitor, "_process_snapshot_failure_logged", False)
    monkeypatch.setattr(windows, "process_snapshot", Mock(side_effect=failure))
    process = SimpleNamespace(info={"pid": 309, "name": "example.exe", "memory_info": SimpleNamespace(rss=123)})
    fallback = Mock(return_value=[process])
    monkeypatch.setattr(monitor.psutil, "process_iter", fallback)

    with caplog.at_level("INFO", logger=monitor.__name__):
        for _ in range(2):
            assert monitor.top_memory_processes() == [{"pid": 309, "name": "example.exe", "rss_bytes": 123}]

    assert fallback.call_count == 2
    fallback.assert_called_with(["pid", "name", "memory_info"], ad_value=None)
    assert len(caplog.records) == 1


def test_snapshot_rejects_invalid_name_pointer():
    buffer = ctypes.create_string_buffer(1024)
    length = fill_snapshot(buffer, [(12, "valid.exe", 1024)])
    windows.ProcessInformation.from_buffer(buffer).ImageName.Buffer = 1
    with pytest.raises(OSError, match="image name"):
        windows.parse_snapshot(buffer, length)
