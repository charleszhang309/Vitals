"""Fixed keyboard vocabulary shared by the Hub and the Mac Agent."""

import ctypes as c
from ctypes import wintypes as w
import logging
import ntpath
import plistlib
import subprocess
from threading import Lock

from mac_agent import keyboard_policy


logger = logging.getLogger(__name__)

PRESETS = {
    "desktop_left": {"windows": "ctrl+win+left", "macos": "ctrl+left"},
    "desktop_right": {"windows": "ctrl+win+right", "macos": "ctrl+right"},
    "snap_left": {"windows": "win+left"},
    "snap_right": {"windows": "win+right"},
    "new_desktop": {"windows": "ctrl+win+d"},
    "close_desktop": {"windows": "ctrl+win+f4"},
    "task_view": {"windows": "win+tab"},
    "mission_control": {"macos": "ctrl+up"},
    "switch_app": {"macos": "cmd+tab"},
    "task_manager": {"windows": "ctrl+shift+escape"},
    "snipping_tool": {"windows": "win+shift+s"},
    "show_desktop": {"windows": "win+d", "macos": "f11"},
    "maximize_window": {"windows": "win+up"},
    "spotlight": {"macos": "cmd+space"},
    "region_screenshot": {"windows": "win+shift+s", "macos": "cmd+shift+4"},
    "screenshot_area": {"macos": "cmd+shift+4"},
}
WIN_MOD = {"ctrl": 0xA2, "alt": 0xA4, "shift": 0xA0, "win": 0x5B, "cmd": 0x5B}
MAC_MOD = {"ctrl": 1 << 18, "alt": 1 << 19, "shift": 1 << 17, "cmd": 1 << 20, "win": 1 << 20}
WIN_KEYS = {**{letter: ord(letter.upper()) for letter in "abcdefghijklmnopqrstuvwxyz0123456789"},
            **{f"f{i}": 0x6F + i for i in range(1, 13)},
            "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "tab": 9, "enter": 13,
            "escape": 27, "space": 32, "backspace": 8, "delete": 46, "home": 36, "end": 35,
            "pageup": 33, "pagedown": 34}
MAC_KEYS = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26, "8": 28, "0": 29,
    "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 40,
}
MAC_MOD_CODES = {"ctrl": 59, "alt": 58, "shift": 56, "cmd": 55, "win": 55}
MAC_KEYS.update({"n": 45, "m": 46, "left": 123, "right": 124, "down": 125, "up": 126,
                 "tab": 48, "enter": 36, "escape": 53, "space": 49, "backspace": 51,
                 "delete": 117, "home": 115, "end": 119, "pageup": 116, "pagedown": 121})
MAC_KEYS.update({f"f{i}": code for i, code in enumerate((122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111), 1)})
MAC_SYMBOLIC_HOTKEYS = {
    32: ("mission_control", "调度中心"),
    36: ("show_desktop", "显示桌面"),
    64: ("spotlight", "聚焦搜索"),
    79: ("desktop_left", "左侧桌面"),
    81: ("desktop_right", "右侧桌面"),
}
MAC_SYMBOLIC_PRESETS = {preset: hotkey_id for hotkey_id, (preset, _) in MAC_SYMBOLIC_HOTKEYS.items()}
MAC_NUMERIC_PAD = 0x200000
MAC_SECONDARY_FN = 0x800000
MAC_SYMBOLIC_MODIFIERS = 0x1E0000 | MAC_SECONDARY_FN
MAC_KEY_FLAGS = {
    **{MAC_KEYS[key]: MAC_SECONDARY_FN | MAC_NUMERIC_PAD for key in ("up", "down", "left", "right")},
    **{MAC_KEYS[key]: MAC_SECONDARY_FN for key in ("home", "end", "pageup", "pagedown")},
    **{MAC_KEYS[f"f{i}"]: MAC_SECONDARY_FN for i in range(1, 13)},
}
CG_EVENT_SOURCE_HID_SYSTEM_STATE = 1
INPUT_LOCK = Lock()
# Only available for app-specific shortcuts, outside the public hotkey vocabulary.
APP_PUNCTUATION = {"\x60": (0xC0, 50), "\\": (0xDC, 42), "/": (0xBF, 44)}


class ForegroundMismatch(RuntimeError):
    pass


def _foreground_matches(platform, expected):
    if platform == "macos":
        from AppKit import NSWorkspace

        workspace = NSWorkspace.sharedWorkspace()
        app = workspace.frontmostApplication()
        return bool(app and app.bundleIdentifier() == expected and workspace.frontmostApplication() == app)

    import psutil

    user32 = c.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = w.HWND
    user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
    window = user32.GetForegroundWindow()
    pid = w.DWORD()
    if not window or not user32.GetWindowThreadProcessId(window, c.byref(pid)) or not pid.value:
        return False
    try:
        image = ntpath.basename(psutil.Process(pid.value).exe())
    except psutil.Error:
        return False
    return image.casefold() == expected.casefold() and user32.GetForegroundWindow() == window


def parse_hotkey(value, *, app_shortcut=False):
    keys = [key.strip().lower() for key in value.split("+")]
    modifiers, key = keys[:-1], keys[-1]
    known = (key in WIN_KEYS and key in MAC_KEYS) or (app_shortcut and key in APP_PUNCTUATION)
    if (not known or len(modifiers) > 4
            or any(item not in WIN_MOD for item in modifiers)
            or len({WIN_MOD[item] for item in modifiers}) != len(modifiers)):
        raise ValueError("无效的快捷键组合")
    return modifiers, key


def text_units(text):
    if not 1 <= len(text) <= 500 or any(ord(char) < 32 and char not in "\n\t" for char in text):
        raise ValueError("文本片段必须为 1–500 个可输入字符")
    encoded = text.encode("utf-16-le")
    return [int.from_bytes(encoded[i:i + 2], "little") for i in range(0, len(encoded), 2)]


def mac_text_chunks(units):
    start = 0
    while start < len(units):
        end = min(start + 20, len(units))
        # Do not split a UTF-16 surrogate pair across events.
        if end < len(units) and 0xD800 <= units[end - 1] <= 0xDBFF:
            end -= 1
        yield units[start:end]
        start = end


def windows_input(modifiers, key, text, *, check_fresh=None):
    class Keyboard(c.Structure):
        _fields_ = [("key", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                    ("time", w.DWORD), ("extra", c.c_size_t)]

    class Mouse(c.Structure):
        _fields_ = [("x", w.LONG), ("y", w.LONG), ("data", w.DWORD), ("flags", w.DWORD),
                    ("time", w.DWORD), ("extra", c.c_size_t)]

    class InputData(c.Union):
        _fields_ = [("keyboard", Keyboard), ("mouse", Mouse)]

    class Input(c.Structure):
        _fields_ = [("kind", w.DWORD), ("data", InputData)]

    events = []

    def add(code, up=False, scan=0, unicode=False):
        extended = code in {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2E, 0x5B}
        flags = (2 if up else 0) | (4 if unicode else int(extended))
        events.append(Input(1, InputData(keyboard=Keyboard(code, scan, flags, 0, 0))))

    if text is not None:
        for unit in text_units(text):
            add(0, scan=unit, unicode=True)
            add(0, up=True, scan=unit, unicode=True)
    else:
        code = APP_PUNCTUATION[key][0] if key in APP_PUNCTUATION else WIN_KEYS[key]
        codes = [WIN_MOD[modifier] for modifier in modifiers] + [code]
        for code in codes:
            add(code)
        for code in reversed(codes):
            add(code, up=True)

    user32 = c.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = w.HWND
    if check_fresh is None and not user32.GetForegroundWindow():
        raise RuntimeError("需要已解锁的交互式桌面")
    send = user32.SendInput
    send.argtypes = [w.UINT, c.POINTER(Input), c.c_int]
    send.restype = w.UINT
    batch = (Input * len(events))(*events)
    if check_fresh is not None:
        check_fresh()
    if send(len(events), batch, c.sizeof(Input)) != len(events):
        raise RuntimeError("Windows 未接受桌面输入")


def mac_symbolic_hotkey(hotkey_id):
    """Return the effective macOS virtual keycode and Quartz modifier flags."""
    preset, name = MAC_SYMBOLIC_HOTKEYS[hotkey_id]
    modifiers, key = parse_hotkey(PRESETS[preset]["macos"])
    default = MAC_KEYS[key], sum(MAC_MOD[modifier] for modifier in modifiers)
    result = subprocess.run(
        ["/usr/bin/defaults", "export", "com.apple.symbolichotkeys", "-"],
        capture_output=True, timeout=2,
    )
    # The preferences domain may not exist for a new account.
    if result.returncode != 0:
        return default
    entry = plistlib.loads(result.stdout).get("AppleSymbolicHotKeys", {}).get(str(hotkey_id))
    if entry is None:
        return default
    if entry.get("enabled") in (False, 0):
        raise RuntimeError(f"这台 Mac 未启用「{name}」快捷键")
    parameters = entry.get("value", {}).get("parameters")
    if parameters and len(parameters) == 3:
        # The first parameter is the character code, which is layout dependent.
        _, code, mask = parameters
        if type(code) is int and 0 <= code < 65535 and type(mask) is int and 0 <= mask < 2**64:
            return code, mask & MAC_SYMBOLIC_MODIFIERS
    return default


def mac_input(modifiers, key, text, *, symbolic_binding=None, check_fresh=None):
    quartz = c.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    foundation = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    quartz.CGEventSourceCreate.argtypes = [c.c_int32]
    quartz.CGEventSourceCreate.restype = c.c_void_p
    quartz.CGEventCreateKeyboardEvent.argtypes = [c.c_void_p, c.c_uint16, c.c_bool]
    quartz.CGEventCreateKeyboardEvent.restype = c.c_void_p
    quartz.CGEventSetFlags.argtypes = [c.c_void_p, c.c_uint64]
    quartz.CGEventKeyboardSetUnicodeString.argtypes = [c.c_void_p, c.c_ulong, c.POINTER(c.c_uint16)]
    quartz.CGEventPost.argtypes = [c.c_uint32, c.c_void_p]
    foundation.CFRelease.argtypes = [c.c_void_p]
    groups = mac_text_chunks(text_units(text)) if text is not None else (None,)
    source = quartz.CGEventSourceCreate(CG_EVENT_SOURCE_HID_SYSTEM_STATE)
    if not source:
        raise RuntimeError("macOS 未接受桌面输入")
    debug_events = [] if logger.isEnabledFor(logging.DEBUG) else None

    def post(code, down, flags, group=None):
        nonlocal check_fresh
        event = quartz.CGEventCreateKeyboardEvent(source, code, down)
        if not event:
            raise RuntimeError("macOS 未接受桌面输入")
        try:
            quartz.CGEventSetFlags(event, flags)
            if group:
                quartz.CGEventKeyboardSetUnicodeString(event, len(group), (c.c_uint16 * len(group))(*group))
            if check_fresh is not None:
                check_fresh()
                # Complete the key sequence once started, including all key-up events.
                check_fresh = None
            quartz.CGEventPost(0, event)
            if debug_events is not None:
                debug_events.append((code, flags, down))
        finally:
            foundation.CFRelease(event)

    code = MAC_KEYS[key] if key else 0
    try:
        if symbolic_binding is not None or code in MAC_KEY_FLAGS:
            if symbolic_binding is not None:
                code, flags = symbolic_binding
            else:
                flags = sum(MAC_MOD[modifier] for modifier in modifiers)
            # Both halves of a navigation or symbolic shortcut carry the effective flags.
            flags |= MAC_KEY_FLAGS.get(code, 0)
            post(code, True, flags)
            post(code, False, flags)
            return

        pressed = []
        flags = 0
        try:
            for modifier in modifiers:
                flags |= MAC_MOD[modifier]
                post(MAC_MOD_CODES[modifier], True, flags)
                pressed.append(modifier)
            for group in groups:
                if group is not None:
                    keyboard_policy.require_enabled()
                post(code, True, flags, group)
                post(code, False, flags, group)
        finally:
            for modifier in reversed(pressed):
                flags &= ~MAC_MOD[modifier]
                post(MAC_MOD_CODES[modifier], False, flags)
    finally:
        foundation.CFRelease(source)
        # Keep log I/O out of the key-down/key-up interval.
        if debug_events is not None:
            for event in debug_events:
                logger.debug("macOS keycode=%d flags=0x%X down=%s", *event)


def dispatch_input(platform, *, audit_device="hub", audit_hub="local", shortcut=None, preset=None, text=None,
                   check_fresh=None, foreground=None):
    if sum(item is not None for item in (shortcut, preset, text)) != 1:
        raise ValueError("只能指定一种桌面输入")
    if preset is not None:
        shortcut = PRESETS.get(preset, {}).get(platform)
        if shortcut is None:
            raise ValueError("此平台不支持该桌面预设")
    modifiers, key = parse_hotkey(shortcut, app_shortcut=bool(foreground)) if shortcut is not None else ([], None)
    if text is not None:
        text_units(text)
    send = {"windows": windows_input, "macos": mac_input}.get(platform)
    if send is None:
        raise ValueError("此平台不支持桌面输入")

    def before_send():
        if check_fresh is not None:
            check_fresh()
        if foreground is not None:
            try:
                if _foreground_matches(platform, foreground):
                    return
            except (ImportError, OSError, RuntimeError):
                pass
            raise ForegroundMismatch()

    with INPUT_LOCK:
        options = {}
        if platform == "macos":
            keyboard_policy.require_enabled()
            if preset in MAC_SYMBOLIC_PRESETS:
                options["symbolic_binding"] = mac_symbolic_hotkey(MAC_SYMBOLIC_PRESETS[preset])
                modifiers, key = [], None
            # Validate and redact before the native operation. Fail closed on an unwritable log.
            detail = ({"text_length": len(text)} if text is not None else
                      {"preset": preset} if preset is not None else {"hotkey": "+".join([*modifiers, key])})
            keyboard_policy.audit(audit_hub, audit_device, detail)
            if key in APP_PUNCTUATION:
                options["symbolic_binding"] = APP_PUNCTUATION[key][1], sum(MAC_MOD[m] for m in modifiers)
                modifiers, key = [], None
        if foreground is not None or check_fresh is not None:
            options["check_fresh"] = before_send
        send(modifiers, key, text, **options)
