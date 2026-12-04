"""Bounded image conversion and one-shot writes to the logged-in Mac pasteboard."""

from functools import cache
from io import BytesIO
from struct import unpack
from threading import RLock

from .heif_canvas import check_canvas, oriented_size

TEXT_BYTES = 1024 * 1024
IMAGE_BYTES = 20 * 1024 * 1024
PIXELS = 40_000_000
# A PNG can be slightly larger than its uncompressed pixels.
PNG_BYTES = IMAGE_BYTES + 1024 * 1024
IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP")
HEIF_MIME_TYPES = {"image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence"}
HEIF_SIZE_ERROR = "HEIC 图片超过 20 MiB 或 4000 万像素"
HEIF_FORMAT_ERROR = "无法读取 HEIC 图片或缺少尺寸信息"
_pasteboard_lock = RLock()


class ClipboardTooLarge(ValueError):
    pass


class PasteboardWriteError(RuntimeError):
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


def _box(source, end):
    start = source.tell()
    size, kind = unpack(">I4s", _read_header(source, 8))
    if size == 1:
        size, = unpack(">Q", _read_header(source, 8))
    elif size == 0:
        size = end - start
    box_end = start + size
    if not source.tell() <= box_end <= end:
        raise ValueError(HEIF_FORMAT_ERROR)
    return kind, box_end


def heif_media_type(source):
    source.seek(0)
    try:
        if source.read(8)[4:] != b"ftyp":
            return None
        end = source.seek(0, 2)
        source.seek(0)
        _, box_end = _box(source, end)
        size = box_end - source.tell()
        if size < 8 or size > 4096 or size % 4:
            return None
        header = _read_header(source, size)
        if header[:4] in {b"avif", b"avis"}:
            return None
        brands = {header[:4], *(header[i:i+4] for i in range(8, size, 4))}
        if brands & {b"heic", b"heix"}:
            return "image/heic"
        if brands & {b"mif1", b"msf1"}:
            return "image/heif"
    except ValueError:
        return None
    finally:
        source.seek(0)


def sniff_image_type(source):
    source.seek(0)
    header = source.read(12)
    source.seek(0)
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header.startswith(b"RIFF") and header[8:] == b"WEBP":
        return "image/webp"
    return heif_media_type(source)


def _heif_dimensions(width, height):
    if not isinstance(width, int) or not isinstance(height, int) or min(width, height) < 1:
        raise ValueError(HEIF_FORMAT_ERROR)
    if width * height > PIXELS:
        raise ClipboardTooLarge(HEIF_SIZE_ERROR)


def _heif_decode_pixels(pixels):
    if pixels > 2 * PIXELS:
        raise ClipboardTooLarge(HEIF_SIZE_ERROR)


def _read_heif(source):
    end = source.seek(0, 2)
    if end > IMAGE_BYTES:
        raise ClipboardTooLarge(HEIF_SIZE_ERROR)
    if heif_media_type(source) is None:
        raise ValueError(HEIF_FORMAT_ERROR)

    contents = _read_header(source, end)
    try:
        primary_size, canvases = check_canvas(contents, _heif_dimensions, _heif_decode_pixels)
    except ClipboardTooLarge:
        raise
    except ValueError:
        raise ValueError(HEIF_FORMAT_ERROR) from None
    return contents, primary_size, canvases


def checked_heif(source):
    return _read_heif(source)[0]


@cache
def _imageio():
    # Load ImageIO with the existing PyObjC runtime. Cocoa already loads CoreGraphics.
    import objc

    api = {}
    bundle = objc.loadBundle("ImageIO", api, bundle_path="/System/Library/Frameworks/ImageIO.framework")
    source_ref, image_ref = b"^{CGImageSource=}", b"^{CGImage=}"
    objc.loadBundleFunctions(bundle, api, [("CGImageSourceGetTypeID", b"Q")], False)
    objc.loadBundleFunctions(None, api, [("CGImageGetTypeID", b"Q")], False)
    objc.registerCFSignature("CGImageSourceRef", source_ref, api["CGImageSourceGetTypeID"]())
    objc.registerCFSignature("CGImageRef", image_ref, api["CGImageGetTypeID"]())
    retained = {"retval": {"already_cfretained": True}}
    objc.loadBundleFunctions(bundle, api, [
        ("CGImageSourceCreateWithData", source_ref + b"@@", "", retained),
        ("CGImageSourceGetPrimaryImageIndex", b"Q" + source_ref),
        ("CGImageSourceCopyPropertiesAtIndex", b"@" + source_ref + b"Q@", "", retained),
        ("CGImageSourceCreateThumbnailAtIndex", image_ref + source_ref + b"Q@", "", retained),
    ], False)
    objc.loadBundleVariables(bundle, api, [(name, b"@") for name in (
        "kCGImagePropertyPixelWidth", "kCGImagePropertyPixelHeight", "kCGImagePropertyOrientation",
        "kCGImageSourceCreateThumbnailFromImageAlways", "kCGImageSourceCreateThumbnailWithTransform",
        "kCGImageSourceThumbnailMaxPixelSize",
    )], False)
    return api


def mac_heif_png(contents, expected_size):
    import objc
    from AppKit import NSBitmapImageRep, NSBitmapImageFileTypePNG
    from Foundation import NSData

    if len(contents) > IMAGE_BYTES:
        raise ClipboardTooLarge(HEIF_SIZE_ERROR)
    with objc.autorelease_pool():
        api = _imageio()
        data = NSData.dataWithBytes_length_(contents, len(contents))
        source = api["CGImageSourceCreateWithData"](data, None)
        if source is None:
            raise ValueError(HEIF_FORMAT_ERROR)
        index = api["CGImageSourceGetPrimaryImageIndex"](source)
        props = api["CGImageSourceCopyPropertiesAtIndex"](source, index, None)
        if props is None:
            raise ValueError(HEIF_FORMAT_ERROR)
        size = (props.get(api["kCGImagePropertyPixelWidth"]), props.get(api["kCGImagePropertyPixelHeight"]))
        _heif_dimensions(*size)
        size = oriented_size(size, props.get(api["kCGImagePropertyOrientation"], 1))
        if size != expected_size:
            raise ValueError(HEIF_FORMAT_ERROR)
        image = api["CGImageSourceCreateThumbnailAtIndex"](source, index, {
            api["kCGImageSourceCreateThumbnailFromImageAlways"]: True,
            api["kCGImageSourceCreateThumbnailWithTransform"]: True,
            api["kCGImageSourceThumbnailMaxPixelSize"]: max(size),
        })
        if image is None:
            raise ValueError(HEIF_FORMAT_ERROR)
        bitmap = NSBitmapImageRep.alloc().initWithCGImage_(image)
        png = bitmap.representationUsingType_properties_(NSBitmapImageFileTypePNG, {}) if bitmap else None
        if png is None:
            raise ValueError(HEIF_FORMAT_ERROR)
        return png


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
            data = NSData.dataWithBytes_length_(png, len(png)) if isinstance(png, bytes) else png
            board.clearContents()
            ok = board.setData_forType_(data, NSPasteboardTypePNG)
    if not ok:
        raise RuntimeError("剪贴板写入失败")


def write_mac_image(source, *, heif, png_only=False):
    with _pasteboard_lock:
        if heif:
            contents, primary_size, _ = _read_heif(source)
            png = mac_heif_png(contents, primary_size)
        else:
            png, _ = image_data(source, png_only=png_only)
        try:
            write_mac(png=png)
        except Exception:
            raise PasteboardWriteError("剪贴板写入失败") from None
        finally:
            del png


def receive(params, client, device, command_id):
    if set(params) == {"kind", "text"} and params["kind"] == "text":
        write_mac(text=checked_text(params["text"]))
        return
    if set(params) != {"kind", "item_id"} or params["kind"] != "image" or type(params["item_id"]) is not int or params["item_id"] < 1:
        raise ValueError("剪贴板指令无效")
    path = f"/api/agents/{device}/commands/{command_id}/clipboard-image"
    with client.stream("GET", path, follow_redirects=False) as reply:
        reply.raise_for_status()
        heif = reply.headers.get("Content-Type", "").partition(";")[0].strip().lower() in HEIF_MIME_TYPES
        limit = IMAGE_BYTES if heif else PNG_BYTES
        data = BytesIO()
        for chunk in reply.iter_bytes(65536):
            if data.tell() + len(chunk) > limit:
                raise ClipboardTooLarge("剪贴板图片传输超过大小限制")
            data.write(chunk)
    data.seek(0)
    write_mac_image(data, heif=heif, png_only=True)
