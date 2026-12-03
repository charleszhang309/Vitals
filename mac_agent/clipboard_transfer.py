"""Bounded image conversion and one-shot writes to the logged-in Mac pasteboard."""

from io import BytesIO
from struct import unpack
from threading import Lock

TEXT_BYTES = 1024 * 1024
IMAGE_BYTES = 20 * 1024 * 1024
PIXELS = 40_000_000
# A PNG can be slightly larger than its uncompressed pixels.
PNG_BYTES = IMAGE_BYTES + 1024 * 1024
IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "HEIF", "HEIC")
_pasteboard_lock = Lock()


class ClipboardTooLarge(ValueError):
    pass


def checked_text(text):
    if not isinstance(text, str) or not text or "\0" in text:
        raise ValueError("剪贴板文本为空或含有无效字符")
    if len(text.encode("utf-8")) > TEXT_BYTES:
        raise ClipboardTooLarge("剪贴板文本超过 1 MiB")
    return text


def _check_dimensions(width, height, channels):
    pixels = width * height
    if not pixels:
        raise ValueError("Empty image")
    if pixels > PIXELS or pixels * channels > IMAGE_BYTES:
        raise ClipboardTooLarge("剪贴板图片超过 20 MiB 解码大小或 4000 万像素")


def _webp_dimensions(source):
    """WebP creates full-size canvases during Image.open, unlike the lazy plugins."""
    header = source.read(30)
    source.seek(0)
    if header[:4] != b"RIFF" or header[8:12] != b"WEBP":
        return
    chunk, size, payload = header[12:16], int.from_bytes(header[16:20], "little"), header[20:]
    if chunk == b"VP8X" and size == 10 and len(payload) == 10:
        width = int.from_bytes(payload[4:7], "little") + 1
        height = int.from_bytes(payload[7:10], "little") + 1
    elif chunk == b"VP8L" and size >= 5 and len(payload) >= 5 and payload[0] == 0x2F:
        packed = int.from_bytes(payload[1:5], "little")
        width, height = (packed & 0x3FFF) + 1, ((packed >> 14) & 0x3FFF) + 1
    elif chunk == b"VP8 " and size >= 10 and len(payload) == 10 and payload[3:6] == b"\x9d\x01\x2a":
        width = int.from_bytes(payload[6:8], "little") & 0x3FFF
        height = int.from_bytes(payload[8:10], "little") & 0x3FFF
    else:
        raise ValueError("Invalid WebP header")
    _check_dimensions(width, height, 4)  # The native decoder uses RGBA or RGBX.


def _read_header(source, length):
    data = source.read(length)
    if len(data) != length:
        raise ValueError("Truncated image")
    return data


def _check_frame(canvas, width, height, left, top, channels):
    _check_dimensions(width, height, channels)
    if left + width > canvas[0] or top + height > canvas[1]:
        raise ValueError("Frame exceeds image canvas")


def _gif_bounds(source):
    width, height, flags = unpack("<HHB2x", _read_header(source, 7))
    _check_dimensions(width, height, 4)

    def skip_palette(packed):
        if packed & 0x80:
            source.seek(3 * (2 << (packed & 7)), 1)

    skip_palette(flags)
    while (marker := _read_header(source, 1)) != b";":
        if marker == b",":
            left, top, frame_width, frame_height, flags = unpack("<HHHHB", _read_header(source, 9))
            _check_frame((width, height), frame_width, frame_height, left, top, 4)
            skip_palette(flags)
        elif marker != b"!":
            raise ValueError("Invalid GIF block")
        _read_header(source, 1)  # Image LZW code size or extension label.
        while (length := _read_header(source, 1)[0]) != 0:
            source.seek(length, 1)


def _png_bounds(source, end):
    if _read_header(source, 8) != b"\x00\x00\x00\x0dIHDR":
        raise ValueError("Invalid PNG header")
    width, height, depth, color = unpack(">IIBB3x", _read_header(source, 13))
    channels = max(4, {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color, 0) * (2 if depth == 16 else 1))
    _check_dimensions(width, height, channels)
    _read_header(source, 4)  # IHDR CRC.
    frames = None
    found = 0
    while True:
        length, kind = unpack(">I4s", _read_header(source, 8))
        next_chunk = source.tell() + length + 4
        if next_chunk > end:
            raise ValueError("Truncated PNG chunk")
        if kind == b"IHDR":
            raise ValueError("Duplicate PNG header")
        if kind == b"acTL":
            if length != 8 or frames is not None:
                raise ValueError("Invalid APNG animation control")
            frames, _ = unpack(">II", _read_header(source, 8))
            if not frames:
                raise ValueError("Empty APNG animation")
        elif kind == b"fcTL":
            if length != 26 or frames is None:
                raise ValueError("Invalid APNG frame control")
            _, frame_width, frame_height, left, top = unpack(">IIIII6x", _read_header(source, 26))
            _check_frame((width, height), frame_width, frame_height, left, top, channels)
            found += 1
        elif kind == b"IEND":
            if length or next_chunk != end or found != (frames or 0):
                raise ValueError("Invalid PNG end or APNG frame count")
            return
        source.seek(next_chunk)


def image_data(source, *, dib=False, png_only=False):
    from PIL import Image, ImageOps

    try:
        signature = source.read(8)
        if signature == b"\x89PNG\r\n\x1a\n":
            end = source.seek(0, 2)
            source.seek(8)
            _png_bounds(source, end)
        elif not png_only and signature[:6] in (b"GIF87a", b"GIF89a"):
            source.seek(6)
            _gif_bounds(source)
        source.seek(0)
        formats = ("PNG",)
        if not png_only:
            _webp_dimensions(source)
            Image.init()
            formats = tuple(name for name in IMAGE_FORMATS if name in Image.OPEN)
        with Image.open(source, formats=formats) as image:
            mode = "RGBA" if image.has_transparency_data else "RGB"
            _check_dimensions(*image.size, max(4, len(image.getbands()) * (2 if ";16" in image.mode else 1)))
            ImageOps.exif_transpose(image, in_place=True)
            frame = image.convert(mode)
            frame.info.clear()
            png = BytesIO()
            frame.save(png, "PNG")
            bitmap = None
            if dib:
                bmp = BytesIO()
                frame.convert("RGB").save(bmp, "BMP")
                bitmap = bmp.getvalue()[14:]  # CF_DIB excludes the BITMAPFILEHEADER.
            return png.getvalue(), bitmap
    except ClipboardTooLarge:
        raise
    except Image.DecompressionBombError:
        raise ClipboardTooLarge("剪贴板图片超过像素限制") from None
    except (OSError, ValueError, SyntaxError, EOFError, RuntimeError):
        raise ValueError("无法解码图片，仅支持 PNG、JPEG、GIF、WebP 和可解码的 HEIC") from None


def write_mac(*, text=None, png=None):
    import objc
    from AppKit import NSPasteboard, NSPasteboardTypePNG, NSPasteboardTypeString
    from Foundation import NSData

    with _pasteboard_lock, objc.autorelease_pool():
        board = NSPasteboard.generalPasteboard()
        if text is not None:
            checked_text(text)
            board.clearContents()
            ok = board.setString_forType_(text, NSPasteboardTypeString)
        else:
            data = NSData.dataWithBytes_length_(png, len(png))
            board.clearContents()
            ok = board.setData_forType_(data, NSPasteboardTypePNG)
    if not ok:
        raise RuntimeError("剪贴板写入失败")


def receive(params, client, device, command_id):
    if set(params) == {"kind", "text"} and params["kind"] == "text":
        write_mac(text=checked_text(params["text"]))
        return
    if set(params) != {"kind", "item_id"} or params["kind"] != "image" or type(params["item_id"]) is not int or params["item_id"] < 1:
        raise ValueError("剪贴板指令无效")
    path = f"/api/agents/{device}/commands/{command_id}/clipboard-image"
    with client.stream("GET", path, follow_redirects=False) as reply:
        reply.raise_for_status()
        data = BytesIO()
        for chunk in reply.iter_bytes(65536):
            if data.tell() + len(chunk) > PNG_BYTES:
                raise ClipboardTooLarge("剪贴板图片传输超过大小限制")
            data.write(chunk)
    data.seek(0)
    png, _ = image_data(data, png_only=True)
    write_mac(png=png)
