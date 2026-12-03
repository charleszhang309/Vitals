"""Windows desktop operations used by the Deck."""

import ctypes
from concurrent.futures import Future
from ctypes import wintypes
from queue import Empty, Queue
from threading import Lock, Thread
from time import monotonic, sleep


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


class ClipboardBusy(OSError):
    pass


def interactive_clipboard_available():
    if not hasattr(ctypes, "WinDLL"):
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    kernel.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    session = wintypes.DWORD()
    console = kernel.WTSGetActiveConsoleSessionId()
    if (console == 0xFFFFFFFF or not kernel.ProcessIdToSessionId(kernel.GetCurrentProcessId(), ctypes.byref(session))
            or session.value != console):
        return False

    class UserObjectFlags(ctypes.Structure):
        _fields_ = [("inherit", wintypes.BOOL), ("reserved", wintypes.BOOL), ("flags", wintypes.DWORD)]

    user.GetProcessWindowStation.restype = wintypes.HANDLE
    user.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                               wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    station = user.GetProcessWindowStation()
    flags, needed = UserObjectFlags(), wintypes.DWORD()
    return bool(station and user.GetUserObjectInformationW(station, 1, ctypes.byref(flags), ctypes.sizeof(flags),
                                                         ctypes.byref(needed)) and flags.flags & 1)  # WSF_VISIBLE


def set_clipboard(text=None, *, png=None, dib=None):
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
    if text is not None:
        formats = [(13, (text + "\0").encode("utf-16-le"))]
    else:
        user.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        user.RegisterClipboardFormatW.restype = wintypes.UINT
        png_format = user.RegisterClipboardFormatW("PNG")
        if not png_format:
            raise ctypes.WinError(ctypes.get_last_error())
        formats = [(png_format, png), (8, dib)]

    # EmptyClipboard needs a real owner window, including in a windowless hub.
    owner = user.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)
    if not owner:
        raise ctypes.WinError(ctypes.get_last_error())
    handles = {}
    try:
        for fmt, data in formats:
            handle = kernel.GlobalAlloc(0x0002, len(data))
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            handles[fmt] = handle
            pointer = kernel.GlobalLock(handle)
            if not pointer:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                ctypes.memmove(pointer, data, len(data))
            finally:
                kernel.GlobalUnlock(handle)
        for attempt in range(6):
            if user.OpenClipboard(owner):
                break
            if attempt == 5:
                raise ClipboardBusy("剪贴板被其他程序占用")
            sleep(0.025)
        try:
            if not user.EmptyClipboard():
                raise ctypes.WinError(ctypes.get_last_error())
            for fmt, _ in formats:
                if not user.SetClipboardData(fmt, handles[fmt]):
                    raise ctypes.WinError(ctypes.get_last_error())
                del handles[fmt]  # Windows now owns this allocation.
        finally:
            user.CloseClipboard()
    finally:
        for handle in handles.values():
            kernel.GlobalFree(handle)
        user.DestroyWindow(owner)
