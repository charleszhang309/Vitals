import asyncio
import ctypes
from datetime import datetime, timezone
from io import BytesIO
from struct import pack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest

from backend import deck_windows
from backend.agents import AgentRegistry, CommandResult, Heartbeat
from backend.host_features import HostFeatures
from backend.scratchpad import Scratchpad
from backend.scratchpad_clipboard import clipboard_router
from mac_agent import clipboard_transfer as transfer


def setup(tmp_path, platform="windows"):
    store = Scratchpad(tmp_path)
    store.initialize()
    registry = AgentRegistry()
    def authenticate(authorization: str = Header(default="")):
        if authorization != "Bearer test":
            raise HTTPException(401)
    app = FastAPI()
    app.include_router(clipboard_router(store, registry, authenticate, platform))
    return TestClient(app), store, registry


def image_item(store, fmt="JPEG", size=(4, 5)):
    data = BytesIO()
    Image.new("RGB", size, "red").save(data, fmt)
    data.seek(0)
    return store.add_file(data, "test.bin", len(data.getvalue()), "application/octet-stream")["id"]


def push(client, item, target="hub"):
    return client.post(f"/api/scratchpad/{item}/clipboard", json={"target": target})


def heif_file(brand=b"heic", dimensions=(4000, 3000), *, extended=False, has_primary=True,
              grid=None, location="idat", item_type=b"hvc1", alternate=None,
              extra_items=(), item_refs=(), extra_grids=(), transforms=()):
    def box(kind, payload):
        if extended and kind == b"ipco":
            return pack(">I4sQ", 1, kind, len(payload) + 16) + payload
        return pack(">I4s", len(payload) + 8, kind) + payload

    ftyp = box(b"ftyp", b"test" + bytes(4) + brand)
    primary_id = 2 if alternate else 1
    primary = box(b"pitm", pack(">IH", 0, primary_id)) if has_primary else b""
    derived = grid is not None or item_type == b"iden"
    entries = [(b"grid" if grid else item_type, dimensions, False, b"")]
    if alternate:
        entries.insert(0, (b"hvc1", alternate, False, b""))
    if derived:
        entries.append((b"hvc1", (320, 320) if grid else dimensions, True, b""))
        item_refs = ((b"dimg", primary_id, len(entries)), *item_refs)
    entries.extend(extra_items)
    items, properties, associations = [], [], []
    for item, (kind, size, hidden, aux_type) in enumerate(entries, 1):
        name = b"\0application/rdf+xml\0\0" if kind == b"mime" else b"\0"
        items.append(box(b"infe", pack(">IHH4s", (2 << 24) | int(hidden), item, 0, kind) + name))
        indices = []
        if size is not None:
            properties.append(box(b"ispe", pack(">III", 0, *size)))
            indices.append(len(properties))
        if aux_type:
            properties.append(box(b"auxC", bytes(4) + aux_type + b"\0"))
            indices.append(len(properties) | 0x80)
        for owner, prop, value in transforms:
            if owner == item:
                properties.append(box(prop, bytes([value])))
                indices.append(len(properties) | 0x80)
        if indices:
            associations.append(pack(">HB", item, len(indices)) + bytes(indices))
    info = box(b"iinf", pack(">IH", 0, len(items)) + b"".join(items))
    ipma = box(b"ipma", pack(">II", 0, len(associations)) + b"".join(associations))
    props = box(b"iprp", box(b"ipco", b"".join(properties)) + ipma)
    refs = box(b"iref", bytes(4) + b"".join(
        box(kind, pack(">HHH", source, 1, target)) for kind, source, target in item_refs
    )) if item_refs else b""
    grids = extra_grids if grid is None else ((primary_id, grid), *extra_grids)
    if not grids:
        return ftyp + box(b"meta", bytes(4) + primary + info + props + refs)
    method, base = (0, len(ftyp) + 8) if location == "mdat" else (1, 0)
    grid_data = bytearray()
    entries = []
    # Grid data spans two extents, both addressed through iloc.
    for item, size in grids:
        payload = pack(">BBBBII", 0, 1, 0, 0, *size) if extended else pack(">BBBBHH", 0, 0, 0, 0, *size)
        offset = base + len(grid_data)
        entries.append(pack(">HHHHIIII", item, method, 0, 2, offset, 4, offset + 4, len(payload) - 4))
        grid_data.extend(payload)
    mdat = box(b"mdat", grid_data) if location == "mdat" else b""
    idat = box(b"idat", grid_data) if location == "idat" else b""
    iloc = box(b"iloc", pack(">IBBH", 1 << 24, 0x44, 0, len(entries)) + b"".join(entries))
    return ftyp + mdat + box(b"meta", bytes(4) + primary + info + props + refs + iloc + idat)


def test_heif_requires_primary_item_even_when_a_tile_extent_exists():
    with pytest.raises(ValueError):
        transfer.checked_heif(BytesIO(heif_file(has_primary=False)))


def test_heif_requires_a_distinguishable_primary_canvas_in_multi_image_files():
    primary, alternate = (4000, 3000), (600, 800)
    file = heif_file(dimensions=primary, alternate=alternate)
    assert transfer._read_heif(BytesIO(file)) == (file, primary, [alternate, primary])
    with pytest.raises(ValueError, match=transfer.HEIF_FORMAT_ERROR):
        transfer.checked_heif(BytesIO(heif_file(dimensions=primary, alternate=primary)))


def test_heif_distinguishes_primary_and_alternate_by_oriented_canvas():
    primary, alternate = (4032, 3024), (3024, 4032)
    mirror = (2, b"imir", 1)
    file = heif_file(dimensions=primary, alternate=alternate, transforms=(mirror,))
    assert transfer._read_heif(BytesIO(file)) == (file, primary, [alternate, primary])

    with pytest.raises(ValueError, match=transfer.HEIF_FORMAT_ERROR):
        transfer.checked_heif(BytesIO(heif_file(dimensions=primary, alternate=alternate,
                                               transforms=((2, b"irot", 1), mirror))))
    with pytest.raises(ValueError, match=transfer.HEIF_FORMAT_ERROR):
        transfer.checked_heif(BytesIO(heif_file(dimensions=primary, alternate=alternate,
                                               transforms=((1, b"irot", 3),))))


@pytest.mark.parametrize("rotation, expected", [
    (0, (4032, 3024)), (1, (3024, 4032)), (2, (4032, 3024)), (3, (3024, 4032)),
])
def test_heif_parser_orients_nonsquare_canvas(rotation, expected):
    file = heif_file(dimensions=(4032, 3024), transforms=((1, b"irot", rotation),))
    assert transfer._read_heif(BytesIO(file)) == (file, expected, [expected])


@pytest.mark.parametrize("primary, grid, extras, refs", [
    pytest.param((320, 320), (320, 320), [
        (b"hvc1", (160, 120), False, b""),
        (b"hvc1", (320, 320), True, b""),
        (b"Exif", None, False, b""),
        (b"mime", None, False, b""),
    ], [(b"thmb", 3, 1), (b"cdsc", 5, 1), (b"cdsc", 6, 1)], id="grid-thumbnail-hidden-exif-xmp"),
    pytest.param((4032, 3024), None, [
        (b"hvc1", (4032, 3024), False, b"urn:mpeg:hevc:2015:auxid:1"),
        (b"hvc1", (768, 576), False, b"urn:com:apple:photo:2018:aux:depth"),
    ], [(b"auxl", 2, 1), (b"auxl", 3, 1)], id="alpha-and-depth"),
    pytest.param((4032, 3024), None, [
        (b"hvc1", (2016, 1512), False, b"urn:com:apple:photo:2020:aux:hdrgainmap"),
    ], [(b"auxl", 2, 1)], id="apple-hdr-gain-map"),
])
def test_heif_counts_only_display_canvases(primary, grid, extras, refs):
    file = heif_file(dimensions=primary, grid=grid, extra_items=extras, item_refs=refs)
    assert transfer._read_heif(BytesIO(file)) == (file, primary, [primary])


@pytest.mark.parametrize("location", ["idat", "mdat"])
@pytest.mark.parametrize("extended", [False, True])
def test_heif_grid_uses_declared_canvas(location, extended):
    def make(size, grid):
        return heif_file(dimensions=size, grid=grid, location=location, extended=extended)

    valid = make((320, 320), (320, 320))
    assert transfer.checked_heif(BytesIO(valid)) == valid
    with pytest.raises(transfer.ClipboardTooLarge):
        transfer.checked_heif(BytesIO(make((320, 320), (8500, 5000))))
    with pytest.raises(ValueError, match=transfer.HEIF_FORMAT_ERROR):
        transfer.checked_heif(BytesIO(make((318, 320), (320, 320))))
    with pytest.raises(ValueError):
        transfer.checked_heif(BytesIO(valid[:-1]))


@pytest.mark.parametrize("hidden, auxiliary, relation", [
    pytest.param(False, b"urn:mpeg:hevc:2015:auxid:1", b"auxl", id="alpha-grid"),
    pytest.param(True, b"", None, id="hidden-grid"),
    pytest.param(False, b"", b"thmb", id="thumbnail-grid"),
])
def test_heif_checks_non_display_grid_outputs(hidden, auxiliary, relation):
    extras = [(b"grid", (320, 320), hidden, auxiliary), (b"hvc1", (320, 320), True, b"")]
    refs = [(b"dimg", 2, 3)]
    if relation:
        refs.append((relation, 2, 1))

    valid = heif_file(extra_items=extras, item_refs=refs, extra_grids=((2, (320, 320)),))
    assert transfer.checked_heif(BytesIO(valid)) == valid
    oversized = heif_file(extra_items=extras, item_refs=refs, extra_grids=((2, (8500, 5000)),))
    with pytest.raises(transfer.ClipboardTooLarge):
        transfer.checked_heif(BytesIO(oversized))


def test_heif_checks_non_display_thumbnail_spatial_extent():
    oversized = heif_file(extra_items=[(b"hvc1", (8500, 5000), False, b"")], item_refs=[(b"thmb", 2, 1)])
    with pytest.raises(transfer.ClipboardTooLarge):
        transfer.checked_heif(BytesIO(oversized))


def test_heif_caps_primary_and_auxiliary_pixels_together():
    size = (8000, 5000)
    alpha = (b"hvc1", size, False, b"urn:mpeg:hevc:2015:auxid:1")
    gain_map = (b"hvc1", (1, 1), False, b"urn:com:apple:photo:2020:aux:hdrgainmap")
    valid = heif_file(dimensions=size, extra_items=[alpha, gain_map], item_refs=[(b"auxl", 2, 1), (b"thmb", 3, 1)])
    assert transfer.checked_heif(BytesIO(valid)) == valid

    for master in (1, 2):
        oversized = heif_file(dimensions=size, extra_items=[alpha, gain_map],
                              item_refs=[(b"auxl", 2, 1), (b"auxl", 3, master)])
        with pytest.raises(transfer.ClipboardTooLarge):
            transfer.checked_heif(BytesIO(oversized))


@pytest.mark.parametrize("item_type", [b"iden", b"hvc1", b"av01"])
def test_heif_accepts_supported_primary_item_types(item_type):
    valid = heif_file(item_type=item_type)
    assert transfer.checked_heif(BytesIO(valid)) == valid


def test_scratchpad_sniffs_new_and_legacy_image_metadata(tmp_path):
    _, store, _ = setup(tmp_path)
    source = heif_file()
    item = store.add_file(BytesIO(source), "test.bin", len(source), "application/octet-stream")
    assert item["image_type"] == "image/heic"
    with store.connect() as db:
        db.execute("UPDATE scratchpad SET image_type = NULL WHERE id = ?", (item["id"],))
    assert store.list_items() == [item]
    assert store.set_pin(item["id"], True)["image_type"] == "image/heic"
    arbitrary = store.add_file(BytesIO(b"other"), "photo.heic", 5, "image/heic")
    assert arbitrary["image_type"] is None


@pytest.mark.parametrize("brand,mime", [(b"heic", "image/heic"), (b"heix", "image/heic"),
                                       (b"mif1", "image/heif"), (b"msf1", "image/heif")])
def test_windows_forwards_checked_heif_untouched_to_mac_agent(tmp_path, monkeypatch, brand, mime):
    client, store, registry = setup(tmp_path)
    source = heif_file(brand, extended=True)
    item = store.add_file(BytesIO(source), "test.bin", len(source), "application/octet-stream")["id"]
    opened = Mock(side_effect=AssertionError("Pillow decoder reached"))
    monkeypatch.setattr(Image, "open", opened)
    monkeypatch.setattr(registry, "wait_result", AsyncMock(return_value=None))
    monkeypatch.setattr(deck_windows, "interactive_clipboard_available", lambda: False)
    heartbeat = Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc), capabilities=["clipboard"])
    registry.heartbeat("mac", heartbeat)
    windows = push(client, item)
    assert windows.status_code == 415
    assert windows.json()["detail"] == "Windows 无法读取 HEIC 图片，请复制到 Mac"
    sent = push(client, item, "mac")
    assert sent.status_code == 202
    command, = registry.heartbeat("mac", heartbeat)["commands"]
    reply = client.get(f"/api/agents/mac/commands/{command['id']}/clipboard-image",
                       headers={"Authorization": "Bearer test"})
    assert reply.headers["content-type"] == mime and reply.content == source
    opened.assert_not_called()


def test_mac_hub_decodes_heif_and_rejects_invalid_bounds_before_conversion(tmp_path, monkeypatch):
    client, store, registry = setup(tmp_path, "macos")
    convert, write = Mock(return_value=b"png"), Mock()
    monkeypatch.setattr(transfer, "mac_heif_png", convert)
    monkeypatch.setattr(transfer, "write_mac", write)

    def add(source):
        return store.add_file(BytesIO(source), "image.HEIF", len(source), "image/heif")["id"]

    valid = heif_file(dimensions=(8000, 5000))  # Exactly 40 MP.
    assert push(client, add(valid)).status_code == 200
    convert.assert_called_once_with(valid, (8000, 5000))
    write.assert_called_once_with(png=b"png")
    for invalid, status in ((heif_file(dimensions=(8001, 5000)), 413),
                            (heif_file(dimensions=(320, 320), grid=(8500, 5000)), 413),
                            (heif_file(has_primary=False), 415),
                            (heif_file(dimensions=None), 415), (valid[:-1], 415)):
        item = add(invalid)
        assert push(client, item).status_code == status
        assert push(client, item, "mac").status_code == 404
    monkeypatch.setattr(transfer, "IMAGE_BYTES", len(valid) - 1)
    assert push(client, add(valid)).status_code == 413
    assert push(client, add(valid), "mac").status_code == 404
    assert convert.call_count == write.call_count == 1


@pytest.mark.parametrize("platform", ["windows", "macos"])
def test_text_images_and_limits(tmp_path, monkeypatch, platform):
    client, store, _ = setup(tmp_path, platform)
    writer = Mock()
    if platform == "windows":
        monkeypatch.setattr(deck_windows, "interactive_clipboard_available", lambda: True)
        monkeypatch.setattr(deck_windows, "set_clipboard", writer)
    else:
        monkeypatch.setattr(transfer, "write_mac", writer)
    text = "🍎" * (transfer.TEXT_BYTES // 4)
    assert push(client, store.add_text(text)["id"]).json() == {"target": "hub", "command_id": None, "status": "succeeded"}
    writer.assert_called_once_with(text=text)
    for fmt in ("PNG", "JPEG", "GIF", "WEBP"):
        assert push(client, image_item(store, fmt)).status_code == 200
        args = writer.call_args.kwargs
        assert Image.open(BytesIO(args["png"])).size == (4, 5)
        if platform == "windows":
            assert int.from_bytes(args["dib"][:4], "little") == 40
    assert push(client, store.add_text(text + "x")["id"]).status_code == 413
    assert push(client, image_item(store, "BMP")).status_code == 415
    assert push(client, store.add_file(BytesIO(b"bad"), "photo.png", 3, "image/png")["id"]).status_code == 415
    monkeypatch.setattr(transfer, "IMAGE_BYTES", 59)
    assert push(client, image_item(store)).status_code == 413
    monkeypatch.setattr(transfer, "PIXELS", 4)
    assert push(client, image_item(store, size=(1, 5))).status_code == 413
    assert push(client, 999).status_code == 404


def test_windows_native_formats_retry_and_busy(tmp_path, monkeypatch):
    client, store, _ = setup(tmp_path)
    kernel, user = Mock(), Mock()
    monkeypatch.setattr(deck_windows, "interactive_clipboard_available", lambda: True)
    buffer = ctypes.create_string_buffer(1024)
    kernel.GlobalAlloc.side_effect = [1, 2, 3]
    kernel.GlobalLock.return_value = ctypes.addressof(buffer)
    user.RegisterClipboardFormatW.return_value = 49321
    user.OpenClipboard.side_effect = [False, True]
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_: kernel if name == "kernel32" else user, raising=False)
    monkeypatch.setattr(deck_windows, "sleep", lambda _: None)
    assert push(client, image_item(store)).status_code == 200
    assert [call.args for call in user.SetClipboardData.call_args_list] == [(49321, 1), (8, 2)]
    user.OpenClipboard.side_effect = [False] * 6
    denied = push(client, store.add_text("private")["id"])
    assert denied.status_code == 409 and denied.json()["detail"] == "剪贴板被其他程序占用"
    kernel.GlobalFree.assert_called_once_with(3)


@pytest.mark.parametrize("console,session,visible,available", [(2, 2, True, True), (2, 0, True, False),
                                                             (2, 2, False, False), (0xFFFFFFFF, 2, True, False)])
def test_windows_clipboard_requires_active_interactive_station(tmp_path, monkeypatch, console, session, visible, available):
    kernel, user = Mock(), Mock()
    kernel.WTSGetActiveConsoleSessionId.return_value = console
    kernel.ProcessIdToSessionId.side_effect = lambda _, output: setattr(output._obj, "value", session) or True
    user.GetUserObjectInformationW.side_effect = lambda _, index, output, *_args: setattr(output._obj, "flags", visible) or True
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_: kernel if name == "kernel32" else user, raising=False)
    assert deck_windows.interactive_clipboard_available() is available
    monkeypatch.setattr("backend.host_features.native_state", lambda _: {})
    monkeypatch.setattr("backend.host_features.control_capabilities", lambda _: [])
    features = HostFeatures({"platform": "windows"}, SimpleNamespace(capabilities=AsyncMock(return_value=[]),
                                                                     has_peripherals=lambda: False))
    assert ("clipboard" in asyncio.run(features.info())["capabilities"]) is available
    client, store, _ = setup(tmp_path)
    writer = Mock()
    monkeypatch.setattr(deck_windows, "set_clipboard", writer)
    reply = push(client, store.add_text("valid text")["id"])
    if available:
        assert reply.status_code == 200
        writer.assert_called_once()
    else:
        assert reply.status_code == 409 and "Windows" in reply.json()["detail"]
        writer.assert_not_called()


@pytest.mark.parametrize("chunk,payload", [
    (b"VP8X", bytes(4) + (7000 - 1).to_bytes(3, "little") * 2),
    (b"VP8L", b"\x2f" + pack("<I", ((3000 - 1) << 14) | (3000 - 1))),
    (b"VP8 ", bytes(3) + b"\x9d\x01\x2a" + pack("<HH", 3000, 3000)),
])
def test_oversized_webp_header_rejected_before_pillow_open(tmp_path, monkeypatch, chunk, payload):
    client, store, _ = setup(tmp_path, "macos")
    webp = b"WEBP" + chunk + pack("<I", len(payload)) + payload + bytes(len(payload) % 2)
    data = b"RIFF" + pack("<I", len(webp)) + webp
    opened = Mock(side_effect=AssertionError("Pillow decoder reached"))
    monkeypatch.setattr(Image, "open", opened)
    item = store.add_file(BytesIO(data), "large.webp", len(data), "image/webp")["id"]
    assert push(client, item).status_code == 413
    opened.assert_not_called()


def test_jpeg_orientation_applied_before_png_and_dib():
    jpeg = BytesIO()
    image = Image.new("RGB", (4, 7), "red")
    exif = image.getexif()
    exif[274] = 6
    image.save(jpeg, "JPEG", exif=exif)
    jpeg.seek(0)
    png, dib = transfer.image_data(jpeg, dib=True)
    with Image.open(BytesIO(png)) as converted:
        assert converted.size == (7, 4) and 274 not in converted.getexif()
    assert int.from_bytes(dib[4:8], "little") == 7
    assert int.from_bytes(dib[8:12], "little") == 4


def test_agent_png_header_checked_before_open(monkeypatch):
    data = BytesIO()
    Image.new("RGBA", (4, 5)).save(data, "PNG")
    data.seek(0)
    monkeypatch.setattr(transfer, "IMAGE_BYTES", 79)
    opened = Mock(side_effect=AssertionError("PNG decoder reached"))
    monkeypatch.setattr(Image, "open", opened)
    with pytest.raises(transfer.ClipboardTooLarge):
        transfer.image_data(data, png_only=True)
    opened.assert_not_called()


@pytest.mark.parametrize("placement", ["before_idat", "after_iend", "not_first"])
def test_png_requires_one_ihdr_first_before_open(monkeypatch, placement):
    from zlib import crc32

    def chunk(kind, body):
        return pack(">I", len(body)) + kind + body + pack(">I", crc32(kind + body))

    source = BytesIO()
    Image.new("RGB", (2, 3), "red").save(source, "PNG", save_all=True,
        append_images=[Image.new("RGB", (2, 3), "blue")], disposal=1)
    data = source.getvalue()
    if placement == "not_first":
        data = data[:8] + chunk(b"tEXt", b"Title\0Test") + data[8:]
    else:
        offset = len(data) if placement == "after_iend" else data.index(b"IDAT") - 4
        second = chunk(b"IHDR", pack(">II", 10000, 10000) + data[24:29])
        data = data[:offset] + second + data[offset:]
    opened = Mock(side_effect=AssertionError("Pillow decoder reached"))
    monkeypatch.setattr(Image, "open", opened)
    with pytest.raises(ValueError):
        transfer.image_data(BytesIO(data), png_only=True)
    opened.assert_not_called()


@pytest.mark.parametrize("fmt, oversized_canvas", [("GIF", True), ("GIF", False), ("PNG", True), ("PNG", False)])
def test_animated_canvas_and_frame_are_bounded_before_open(monkeypatch, fmt, oversized_canvas):
    from zlib import crc32

    source = BytesIO()
    Image.new("RGB", (2, 3), "red").save(
        source, fmt, save_all=True, append_images=[Image.new("RGB", (2, 3), "blue")],
        disposal=2 if fmt == "GIF" else 1)
    original = source.getvalue()
    png, _ = transfer.image_data(BytesIO(original), png_only=fmt == "PNG")
    with Image.open(BytesIO(png)) as image:
        assert image.size == (2, 3)

    data = bytearray(original)
    if fmt == "GIF":
        # The logical screen contains two frames. Change the second rectangle.
        offset = 6 if oversized_canvas else original.rindex(b",") + 5
        data[offset:offset + 4] = pack("<HH", 10000, 10000)
    else:
        chunk = 12 if oversized_canvas else original.rindex(b"fcTL")
        offset = chunk + (4 if oversized_canvas else 8)
        length = int.from_bytes(data[chunk - 4:chunk], "big")
        data[offset:offset + 8] = pack(">II", 10000, 10000)
        crc = chunk + 4 + length
        data[crc:crc + 4] = pack(">I", crc32(data[chunk:crc]))

    opened = Mock(side_effect=AssertionError("Pillow decoder reached"))
    monkeypatch.setattr(Image, "open", opened)
    with pytest.raises(transfer.ClipboardTooLarge):
        transfer.image_data(BytesIO(data), png_only=fmt == "PNG")
    opened.assert_not_called()


def test_agent_pending_authenticated_image_and_result(tmp_path, monkeypatch):
    client, store, registry = setup(tmp_path)
    heartbeat = Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc), capabilities=["clipboard"])
    registry.heartbeat("mac", heartbeat)
    item = image_item(store)
    convert = Mock(wraps=transfer.image_data)
    monkeypatch.setattr(transfer, "image_data", convert)
    monkeypatch.setattr(registry, "wait_result", AsyncMock(return_value=None))
    pending = push(client, item, "mac")
    assert pending.status_code == 202 and pending.json()["status"] == "pending"
    cmd_id = pending.json()["command_id"]
    url = f"/api/agents/mac/commands/{cmd_id}/clipboard-image"
    auth = {"Authorization": "Bearer test"}
    assert client.get(url, headers=auth).status_code == 404
    assert registry.heartbeat("mac", heartbeat)["commands"] == [
        {"id": cmd_id, "action": "clipboard_set", "payload": {"kind": "image", "item_id": item}}]
    assert client.get(url).status_code == 401
    assert client.get(url.replace("/mac/", "/other/"), headers=auth).status_code == 404
    convert.assert_called_once()
    first = client.get(url, headers=auth)
    assert Image.open(BytesIO(first.content)).format == "PNG"
    assert client.get(url, headers=auth).content == first.content
    convert.assert_called_once()
    registry.result("mac", UUID(cmd_id), CommandResult(ok=True))
    assert client.get(url, headers=auth).status_code == 404
    monkeypatch.setattr(registry, "wait_result", AsyncMock(return_value=CommandResult(ok=False, message="private")))
    response = push(client, item, "mac")
    assert response.status_code == 409 and "private" not in response.text
    heartbeat.os = "iPadOS"
    registry.heartbeat("ipad", heartbeat)
    assert push(client, item, "ipad").status_code == 409
    heartbeat.os, heartbeat.capabilities = "macos", ["clipboard_set"]
    registry.heartbeat("old", heartbeat)
    assert push(client, item, "old").status_code == 409
    assert push(client, item, "unknown").status_code == 404


def test_invalid_remote_image_rejected_before_command_is_visible(tmp_path, monkeypatch):
    client, store, registry = setup(tmp_path)
    heartbeat = Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc), capabilities=["clipboard"])
    registry.heartbeat("mac", heartbeat)
    wait = AsyncMock(return_value=None)
    monkeypatch.setattr(registry, "wait_result", wait)
    invalid = store.add_file(BytesIO(b"broken"), "bad.jpg", 6, "image/jpeg")["id"]
    assert push(client, invalid, "mac").status_code == 415
    valid = image_item(store)
    monkeypatch.setattr(transfer, "PIXELS", 1)
    assert push(client, valid, "mac").status_code == 413
    monkeypatch.setattr(transfer, "image_data", Mock(side_effect=AssertionError("ineligible conversion")))
    assert push(client, valid, "missing").status_code == 404
    assert registry.heartbeat("mac", heartbeat)["commands"] == []
    wait.assert_not_awaited()


def test_image_cache_keeps_pending_commands_and_reclaims_late_results(tmp_path, monkeypatch):
    from backend.scratchpad_clipboard import read_image

    client, store, registry = setup(tmp_path)
    heartbeat = Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc), capabilities=["clipboard"])
    registry.heartbeat("mac", heartbeat)
    item = image_item(store)
    size = len(read_image(store, item)[0])
    monkeypatch.setattr(transfer, "PNG_BYTES", (size + 3) // 4)
    monkeypatch.setattr(registry, "wait_result", AsyncMock(return_value=None))
    first = push(client, item, "mac")
    assert first.status_code == 202
    assert push(client, item, "mac").status_code == 429
    command, = registry.heartbeat("mac", heartbeat)["commands"]
    url = f"/api/agents/mac/commands/{command['id']}/clipboard-image"
    assert len(client.get(url, headers={"Authorization": "Bearer test"}).content) == size
    registry.result("mac", UUID(command["id"]), CommandResult(ok=True))
    assert push(client, item, "mac").status_code == 202


def test_acknowledgement_wakes_waiting_request(tmp_path, monkeypatch):
    client, store, registry = setup(tmp_path)
    item = store.add_text("clipboard text")["id"]
    heartbeat = Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc), capabilities=["clipboard"])
    registry.heartbeat("mac", heartbeat)
    async def check():
        enqueued = asyncio.Event()
        original = registry.enqueue
        def enqueue(*args):
            receipt = original(*args)
            enqueued.set()
            return receipt
        monkeypatch.setattr(registry, "enqueue", enqueue)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as api:
            waiting = asyncio.create_task(api.post(f"/api/scratchpad/{item}/clipboard", json={"target": "mac"}))
            await asyncio.wait_for(enqueued.wait(), 2)
            cmd, = registry.heartbeat("mac", heartbeat)["commands"]
            assert cmd["payload"] == {"kind": "text", "text": "clipboard text"}
            await asyncio.to_thread(registry.result, "mac", UUID(cmd["id"]), CommandResult(ok=True))
            reply = await asyncio.wait_for(waiting, 2)
            assert reply.json() == {"status": "succeeded", "target": "mac", "command_id": cmd["id"]}
            assert registry.devices["mac"].commands[UUID(cmd["id"])].payload == {}
    asyncio.run(check())
