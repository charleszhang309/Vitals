"""Event-driven foreground identity. All HWND and process access stays on the hook thread."""
import ctypes as ct
from ctypes import wintypes as wt
from datetime import datetime, timezone
import ntpath
import os
from threading import Event, Thread


def exe_name(path):
    return ntpath.basename(path).lower()


def ignored(app, window_class, pid):
    return (pid == os.getpid() or app in {"vitals.exe", "vitals-desktop.exe", "vitals-hub.exe"}
            or window_class in {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "XamlExplorerHostIslandWindow", "MultitaskingViewFrame"}
            or (window_class == "Windows.UI.Core.CoreWindow" and app in {"startmenuexperiencehost.exe", "searchhost.exe"}))


class Debounce:
    def __init__(self, loop, publish):
        self.loop = loop
        self.publish = publish
        self.timer = None
        self.last = None
        self.closed = False

    def offer(self, value):
        if self.closed:
            return
        if self.timer:
            self.timer.cancel()
        if value[0] != self.last:
            self.timer = self.loop.call_later(0.25, self.emit, value)

    def emit(self, value):
        self.last = value[0]
        self.publish({"app": self.last, "name": value[1], "at": datetime.now(timezone.utc).isoformat()})

    def close(self):
        self.closed = True
        if self.timer:
            self.timer.cancel()


def file_description(path):
    version = ct.windll.version
    size = version.GetFileVersionInfoSizeW(path, None)
    if not 0 < size <= 1024 * 1024:
        return None
    data = ct.create_string_buffer(size)
    if not version.GetFileVersionInfoW(path, 0, size, data):
        return None
    ptr, length = ct.c_void_p(), wt.UINT()

    def query(key):
        return version.VerQueryValueW(data, key, ct.byref(ptr), ct.byref(length)) and ptr.value

    if query(r"\VarFileInfo\Translation") and length.value >= 4:
        lang, codepage = (wt.WORD * 2).from_address(ptr.value)
        if query(fr"\StringFileInfo\{lang:04x}{codepage:04x}\FileDescription") and length.value:
            return ct.wstring_at(ptr.value, min(length.value, 200)).rstrip("\0").strip()
    return None


def identify(user, kernel, hwnd):
    pid = wt.DWORD()
    if not hwnd or not user.GetWindowThreadProcessId(wt.HWND(hwnd), ct.byref(pid)):
        return None
    handle = kernel.OpenProcess(0x1000, False, pid.value)
    if not handle:
        return None
    try:
        path, size = ct.create_unicode_buffer(32768), wt.DWORD(32768)
        if not kernel.QueryFullProcessImageNameW(wt.HANDLE(handle), 0, path, ct.byref(size)):
            return None
    finally:
        kernel.CloseHandle(wt.HANDLE(handle))
    cls = ct.create_unicode_buffer(256)
    user.GetClassNameW(wt.HWND(hwnd), cls, len(cls))
    app = exe_name(path.value)
    if not app or len(app) > 128 or ignored(app, cls.value, pid.value):
        return None
    return app, file_description(path.value) or ntpath.splitext(ntpath.basename(path.value))[0]


class WindowsForeground:
    def __init__(self, loop, publish):
        self.loop = loop
        self.debounce = Debounce(loop, publish)
        self.thread = Thread(target=self.run, name="vitals-foreground", daemon=True)
        self.ready = Event()
        self.thread_id = None

    def start(self):
        self.thread.start()

    def run(self):
        try:
            user, kernel = ct.WinDLL("user32"), ct.WinDLL("kernel32")
            kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
            kernel.OpenProcess.restype = wt.HANDLE
            kernel.QueryFullProcessImageNameW.argtypes = (wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD))
            user.GetForegroundWindow.restype = wt.HWND
            callback_type = ct.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)
            user.SetWinEventHook.argtypes = (wt.DWORD, wt.DWORD, wt.HMODULE, callback_type, wt.DWORD, wt.DWORD, wt.DWORD)
            user.SetWinEventHook.restype = wt.HANDLE

            @callback_type
            def changed(_hook, _event, hwnd, _object, _child, _thread, _time):
                value = identify(user, kernel, hwnd)
                if value:
                    self.loop.call_soon_threadsafe(self.debounce.offer, value)

            msg = wt.MSG()
            user.PeekMessageW(ct.byref(msg), None, 0, 0, 0)
            self.thread_id = kernel.GetCurrentThreadId()
            hook = user.SetWinEventHook(3, 3, None, changed, 0, 0, 0)  # EVENT_SYSTEM_FOREGROUND, OUTOFCONTEXT
            self.ready.set()
            if hook:
                try:
                    changed(hook, 3, user.GetForegroundWindow(), 0, 0, 0, 0)
                    while user.GetMessageW(ct.byref(msg), None, 0, 0) > 0:
                        user.TranslateMessage(ct.byref(msg))
                        user.DispatchMessageW(ct.byref(msg))
                finally:
                    user.UnhookWinEvent(wt.HANDLE(hook))
        finally:
            self.ready.set()

    def close(self):
        self.debounce.close()
        self.ready.wait()
        if self.thread.is_alive() and self.thread_id:
            ct.windll.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)
        self.thread.join()
