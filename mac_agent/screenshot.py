"""Capture and compress one snapshot of the active desktop."""

import ctypes
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory



MAX_WIDTH = 2560
MAX_HEIGHT = 8192
MAX_BYTES = 6 * 1024 * 1024
SCREEN_RECORDING_HELP = "请给 Vitals 授予录屏权限，然后重启 Vitals。"


class ScreenRecordingDenied(RuntimeError):
    pass


def compress_screen(image):
    from PIL import Image, features

    if image.width > MAX_WIDTH:
        image.thumbnail((MAX_WIDTH, image.height), resample=Image.Resampling.LANCZOS)
    if image.height > MAX_HEIGHT:
        raise RuntimeError("截图格式或尺寸无效")
    use_webp = features.check("webp")
    fmt = "WEBP" if use_webp else "JPEG"
    options = {"method": 6} if use_webp else {"optimize": True}
    with image.convert("RGB") as clean:
        clean.info.clear()
        for quality in (88, 72, 54, 38):
            with BytesIO() as target:
                clean.save(target, fmt, quality=quality, **options)
                if target.tell() <= MAX_BYTES:
                    return f"image/{fmt.lower()}", target.getvalue()
    raise RuntimeError("截图超过大小限制")


def _screen_capture_function(name):
    graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    function = getattr(graphics, name, None)
    if function is not None:
        function.argtypes = ()
        function.restype = ctypes.c_bool
    return function


def screen_recording_allowed():
    try:
        preflight = _screen_capture_function("CGPreflightScreenCaptureAccess")
    except OSError:
        return False
    if preflight is None:
        return True
    return preflight()


def request_screen_capture_access():
    if screen_recording_allowed():
        return True
    request = _screen_capture_function("CGRequestScreenCaptureAccess")
    return request is not None and request()


def permission_main():
    if sys.argv[1:] == ["--screen-capture-status"]:
        allowed = screen_recording_allowed()
    elif sys.argv[1:] == ["--request-screen-capture"]:
        allowed = request_screen_capture_access()
    else:
        raise SystemExit("Expected a screen capture permission operation")
    print(json.dumps({"allowed": allowed}))


def capture_mac():
    from PIL import Image

    if not screen_recording_allowed():
        raise ScreenRecordingDenied(SCREEN_RECORDING_HELP)
    with TemporaryDirectory(prefix="vitals-screenshot-") as directory:
        path = Path(directory) / "screen.png"
        capture = subprocess.run(
            ["/usr/sbin/screencapture", "-x", "-m", "-t", "png", str(path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
        if capture.returncode:
            raise RuntimeError("Mac 当前无法截图，请在设备上登录并解锁桌面。")
        with path.open("rb") as source:
            path.unlink()
            with Image.open(source, formats=["PNG"]) as image:
                return compress_screen(image)


if __name__ == "__main__":
    permission_main()
