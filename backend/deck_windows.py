"""Windows desktop operations used by the Deck."""

import ctypes
from concurrent.futures import Future
from ctypes import wintypes
from queue import Empty, Queue
from threading import Lock, Thread
from time import monotonic


def _set_execution_state(active):
    set_state = ctypes.WinDLL("kernel32", use_last_error=True).SetThreadExecutionState
    set_state.argtypes = [wintypes.DWORD]
    set_state.restype = wintypes.DWORD
    # ES_CONTINUOUS, optionally with ES_SYSTEM_REQUIRED and ES_DISPLAY_REQUIRED.
    if not set_state(0x80000003 if active else 0x80000000):
        raise ctypes.WinError(ctypes.get_last_error())


class WindowsKeepAwake:
    def __init__(self):
        self._requests = Queue()
        self._lock = Lock()
        self._worker = None

    def _run(self):
        # Windows ties the sleep assertion to the thread that acquires it.
        active = False
        deadline = None
        while True:
            timeout = None if deadline is None else max(0, deadline - monotonic())
            try:
                action, minutes, receipt = self._requests.get(timeout=timeout)
            except Empty:
                action, minutes, receipt = "off", 0, None
            try:
                expired = deadline is not None and deadline <= monotonic()
                enable = action == "on" or (action == "toggle" and (not active or expired))
                if enable != active:
                    _set_execution_state(enable)
                active = enable
                deadline = monotonic() + 60 * minutes if active and minutes else None
                if receipt is not None:
                    receipt.set_result(active)
            except OSError as error:
                if receipt is None:
                    # Retry a failed timeout release without busy-looping.
                    deadline = monotonic() + 1
                else:
                    receipt.set_exception(error)
            if action == "close":
                return

    def set(self, action, minutes):
        with self._lock:
            if self._worker is None:
                if action == "off":
                    return False
                self._worker = Thread(target=self._run, name="deck-keep-awake", daemon=True)
                self._worker.start()
            receipt = Future()
            self._requests.put((action, minutes, receipt))
            return receipt.result()

    def close(self):
        with self._lock:
            if self._worker is not None:
                receipt = Future()
                self._requests.put(("close", 0, receipt))
                self._worker.join()
                self._worker = None
                receipt.result()


def set_clipboard(text):
    data = (text + "\0").encode("utf-16-le")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalFree.restype = wintypes.HGLOBAL
    user.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                     wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
    user.CreateWindowExW.restype = wintypes.HWND
    user.DestroyWindow.argtypes = [wintypes.HWND]
    user.OpenClipboard.argtypes = [wintypes.HWND]
    user.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user.SetClipboardData.restype = wintypes.HANDLE

    # EmptyClipboard needs a real owner window, including in a windowless hub.
    owner = user.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)
    if not owner:
        raise ctypes.WinError(ctypes.get_last_error())
    handle = None
    try:
        handle = kernel.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        pointer = kernel.GlobalLock(handle)
        if not pointer:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            kernel.GlobalUnlock(handle)
        if not user.OpenClipboard(owner):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not user.EmptyClipboard() or not user.SetClipboardData(13, handle):  # CF_UNICODETEXT
                raise ctypes.WinError(ctypes.get_last_error())
            handle = None  # After SetClipboardData succeeds Windows owns the memory.
        finally:
            user.CloseClipboard()
    finally:
        if handle:
            kernel.GlobalFree(handle)
        user.DestroyWindow(owner)
