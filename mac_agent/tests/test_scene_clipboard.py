from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
from PIL import Image
import pytest

from mac_agent import agent, clipboard_transfer as transfer, desktop_input, macos, native_mac, scene_clock, scene_control
from mac_agent.core_audio import AudioPropertyError, CoreAudio
from mac_agent.quick_controls import QuickControls, ScriptError


HUB_ZERO_MS = 2_000_000_000_000
CURRENT_EPOCH = "a" * 32


def scene_command(identifier, action, payload, generation=1, *, epoch=CURRENT_EPOCH, deadline=106):
    return {"id": identifier, "action": action, "payload": payload, "scene_epoch": epoch,
            "scene_generation": generation, "scene_deadline_ms": HUB_ZERO_MS + deadline * 1000}


def test_agent_clipboard_uses_authenticated_client_and_pasteboard(tmp_path, monkeypatch):
    board = Mock()
    kit = SimpleNamespace(NSPasteboard=Mock(generalPasteboard=lambda: board), NSPasteboardTypeString="string",
                          NSPasteboardTypePNG="png")
    monkeypatch.setitem(sys.modules, "AppKit", kit)
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(NSData=Mock(dataWithBytes_length_=lambda b, n: b)))
    monkeypatch.setitem(sys.modules, "objc", SimpleNamespace(autorelease_pool=nullcontext))
    data = BytesIO()
    Image.new("RGBA", (4, 3)).save(data, "PNG")
    reports = []
    def hub(request):
        assert request.headers["authorization"] == "Bearer test"
        if request.method == "GET":
            assert request.url.path == "/api/agents/mac/commands/image/clipboard-image"
            return httpx.Response(200, content=data.getvalue())
        reports.append(request.content)
        return httpx.Response(204)
    commands = [{"id": "text", "action": "clipboard_set", "payload": {"kind": "text", "text": "私人文字"}},
                {"id": "image", "action": "clipboard_set", "payload": {"kind": "image", "item_id": 2}}]
    with httpx.Client(base_url="http://hub", headers={"Authorization": "Bearer test"}, transport=httpx.MockTransport(hub)) as client:
        agent.process_commands(client, SimpleNamespace(device_id="mac"), commands * 2, tmp_path, None, None, None, None)
    board.setString_forType_.assert_called_once_with("私人文字", "string")
    png, kind = board.setData_forType_.call_args.args
    assert Image.open(BytesIO(png)).size == (4, 3) and kind == "png"
    assert len(reports) == 2 and all(b'"ok":true' in r for r in reports)
    assert "私人文字" not in (tmp_path / "command-receipts.json").read_text(encoding="utf-8")


def test_agent_limits_untrusted_download(monkeypatch):
    writer = Mock()
    monkeypatch.setattr(transfer, "write_mac", writer)
    monkeypatch.setattr(transfer, "PNG_BYTES", 10)
    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"x"*11))) as client:
        with pytest.raises(transfer.ClipboardTooLarge):
            transfer.receive({"kind": "image", "item_id": 2}, client, "mac", "id")
    writer.assert_not_called()


@pytest.fixture(params=[
    pytest.param(("iphone_style_grid.heic", (128, 64), (32, 32), (96, 32)), id="landscape"),
    pytest.param(("iphone_style_grid_rotated.heic", (64, 128), (32, 32), (32, 96)), id="portrait"),
])
def iphone_style_heic(request):
    # x265-encoded red and blue tiles in a 2x1 primary grid, with a separate HEVC thumbnail.
    # The portrait fixture adds a clockwise irot to the same encoded grid.
    filename, expected, red_at, blue_at = request.param
    contents = (Path(__file__).parent / "fixtures" / filename).read_bytes()
    return contents, expected, red_at, blue_at


def test_heif_tiled_photo_with_encoded_thumbnail_has_one_canvas(iphone_style_heic):
    contents, expected, _, _ = iphone_style_heic
    assert transfer._read_heif(BytesIO(contents)) == (contents, expected, [expected])


@pytest.mark.skipif(sys.platform != "darwin", reason="ImageIO requires macOS")
def test_imageio_decodes_the_encoded_primary_grid(iphone_style_heic):
    pytest.importorskip("AppKit")
    fixture, expected, red_at, blue_at = iphone_style_heic
    contents, size, _ = transfer._read_heif(BytesIO(fixture))
    assert size == expected
    png = transfer.mac_heif_png(contents, size)
    with Image.open(BytesIO(bytes(png))) as image:
        assert image.size == expected
        red = image.getpixel(red_at)
        blue = image.getpixel(blue_at)
        assert red[0] > red[2] and blue[2] > blue[0]


@pytest.mark.parametrize("index, rotation, orientation, alternate", [
    pytest.param(0, 0, None, (3024, 4032), id="imageio-exposes-fewer-items"),
    pytest.param(1, 2, 3, (3024, 4032), id="imageio-exposes-more-items"),
    pytest.param(1, 1, 5, (4032, 3024), id="left-mirrored"),
    pytest.param(1, 3, 6, (4032, 3024), id="right"),
    pytest.param(1, 3, 7, (4032, 3024), id="right-mirrored"),
    pytest.param(1, 1, 8, (4032, 3024), id="left"),
])
def test_agent_converts_checked_heif_with_oriented_imageio_before_pasteboard(monkeypatch, index, rotation,
                                                                          orientation, alternate):
    from struct import pack

    def box(kind, payload):
        return pack(">I4s", len(payload) + 8, kind) + payload

    ispe = box(b"ispe", pack(">III", 0, 4032, 3024))
    ispe += box(b"ispe", pack(">III", 0, *alternate))
    ispe += box(b"irot", bytes([rotation]))
    primary_properties = b"\x01\x83"
    if orientation in (5, 7):
        ispe += box(b"imir", b"\x00")
        primary_properties += b"\x84"
    pitm = box(b"pitm", pack(">IH", 0, 2))
    info = box(b"iinf", pack(">IH", 0, 2) + b"".join(
        box(b"infe", pack(">IHH4sB", 2 << 24, item, 0, b"hvc1", 0)) for item in (1, 2)
    ))
    ipma = box(b"ipma", pack(">IIHBBHB", 0, 2, 1, 1, 2, 2, len(primary_properties)) + primary_properties)
    heif = box(b"ftyp", b"heic" + bytes(4)) + box(b"meta", bytes(4) + pitm + info + box(b"iprp", box(b"ipco", ispe) + ipma))
    raw_primary = {"width": 4032, "height": 3024}
    if orientation is not None:
        raw_primary["orientation"] = orientation
    alternate_props = {"width": alternate[0], "height": alternate[1]}
    sizes = [alternate_props, raw_primary, None] if index else [raw_primary]
    create = Mock(return_value="source")
    primary = Mock(return_value=index)
    props = Mock(side_effect=lambda _source, at, _options: sizes[at] if 0 <= at < len(sizes) else None)
    thumbnail = Mock(return_value="oriented")
    bitmap = Mock()
    png = object()
    bitmap.representationUsingType_properties_.return_value = png
    rep = Mock()
    rep.alloc.return_value.initWithCGImage_.return_value = bitmap
    board = Mock()
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSBitmapImageRep=rep, NSBitmapImageFileTypePNG=4,
                        NSPasteboard=Mock(generalPasteboard=lambda: board), NSPasteboardTypePNG="png",
                        NSPasteboardTypeString="string"))
    native_data = SimpleNamespace(dataWithBytes_length_=Mock(side_effect=lambda b, n: b))
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(NSData=native_data))
    monkeypatch.setitem(sys.modules, "objc", SimpleNamespace(autorelease_pool=nullcontext))
    monkeypatch.setattr(transfer, "_imageio", lambda: {
        "CGImageSourceCreateWithData": create, "CGImageSourceCopyPropertiesAtIndex": props,
        "CGImageSourceGetPrimaryImageIndex": primary, "CGImageSourceGetCount": lambda _source: len(sizes),
        "CGImageSourceCreateThumbnailAtIndex": thumbnail,
        "kCGImagePropertyPixelWidth": "width", "kCGImagePropertyPixelHeight": "height",
        "kCGImagePropertyOrientation": "orientation",
        "kCGImageSourceCreateThumbnailFromImageAlways": "always",
        "kCGImageSourceCreateThumbnailWithTransform": "transform",
        "kCGImageSourceThumbnailMaxPixelSize": "max",
    })
    reply = lambda _: httpx.Response(200, content=heif, headers={"Content-Type": "image/heic"})
    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(reply)) as client:
        payload = {"kind": "image", "item_id": 2}
        transfer.receive(payload, client, "mac", "id")
        create.assert_called_once_with(heif, None)
        primary.assert_called_once_with("source")
        props.assert_called_once_with("source", index, None)
        thumbnail.assert_called_once_with("source", index, {"always": True, "transform": True, "max": 4032})
        rep.alloc.return_value.initWithCGImage_.assert_called_once_with("oriented")
        board.setData_forType_.assert_called_once_with(png, "png")
        native_data.dataWithBytes_length_.assert_called_once_with(heif, len(heif))
        primary.return_value = 0 if index else len(sizes)
        with pytest.raises(ValueError, match=transfer.HEIF_FORMAT_ERROR):
            transfer.receive(payload, client, "mac", "id")
        primary.return_value = index
        sizes[index] = alternate_props
        with pytest.raises(ValueError, match=transfer.HEIF_FORMAT_ERROR):
            transfer.receive(payload, client, "mac", "id")
        sizes[index] = {**raw_primary, "height": 3023}
        with pytest.raises(ValueError, match=transfer.HEIF_FORMAT_ERROR):
            transfer.receive(payload, client, "mac", "id")
        sizes[index] = {"width": 10000, "height": 10000}
        with pytest.raises(transfer.ClipboardTooLarge):
            transfer.receive(payload, client, "mac", "id")
        assert thumbnail.call_count == board.setData_forType_.call_count == 1


def test_mac_image_conversions_wait_for_previous_pasteboard_delivery(monkeypatch):
    delivering, release, second_started, second_conversion = (Event() for _ in range(4))

    def convert(source, **_):
        if source.getvalue() == b"second":
            second_conversion.set()
        return source.getvalue(), None

    def write(*, png):
        if png == b"first":
            delivering.set()
            assert release.wait(2)

    def second():
        second_started.set()
        transfer.write_mac_image(BytesIO(b"second"), heif=False)

    monkeypatch.setattr(transfer, "image_data", convert)
    monkeypatch.setattr(transfer, "write_mac", write)
    with ThreadPoolExecutor(max_workers=2) as tasks:
        first = tasks.submit(transfer.write_mac_image, BytesIO(b"first"), heif=False)
        try:
            assert delivering.wait(1)
            later = tasks.submit(second)
            assert second_started.wait(1)
            assert not second_conversion.wait(0.05)
        finally:
            release.set()
        first.result(1)
        later.result(1)
        assert second_conversion.is_set()


@pytest.mark.parametrize("advertisement", [{}, {"scene_unconfirmed_receipt": False}, {"scene_unconfirmed_receipt": True}])
def test_unconfirmed_receipt_requires_hub_support(tmp_path, monkeypatch, advertisement):
    write = Mock(side_effect=scene_clock.SceneCommandRejected("unconfirmed"))
    monkeypatch.setattr(scene_control, "write", write)
    command = {"id": "write", "action": "scene_write", "payload": {"field": "media"}, **advertisement}
    media_refresh = Event()
    receipts = []

    def hub(request):
        receipt = json.loads(request.content)
        receipts.append(receipt)
        if not advertisement.get("scene_unconfirmed_receipt") and "code" in receipt:
            return httpx.Response(422)
        return httpx.Response(204)

    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(hub)) as client:
        agent.process_commands(client, SimpleNamespace(device_id="mac"), [command], tmp_path, None, None, None,
                               media_refresh, scene_inbox=Mock())
    if advertisement.get("scene_unconfirmed_receipt"):
        assert receipts == [{"ok": False, "code": "unconfirmed"}]
    else:
        receipt, = receipts
        assert set(receipt) == {"ok", "message"} and receipt["ok"] is False and receipt["message"]
    assert media_refresh.is_set()


@pytest.mark.parametrize("status,retry", [(400, False), (404, False), (409, False), (422, False),
                                         (401, True), (408, True), (429, True), (503, True)])
def test_command_receipts_only_retry_transient_failures(tmp_path, monkeypatch, caplog, status, retry):
    clock = [1000]
    monkeypatch.setattr(agent, "time", lambda: clock[0])
    write = Mock(return_value=None)
    monkeypatch.setattr(agent, "execute_command", write)
    command = {"id": "first", "action": "volume_set"}
    followup = {"id": "next", "action": "volume_set"}
    posted = []

    def hub(request):
        identifier = request.url.path.split("/")[-2]
        posted.append(identifier)
        return httpx.Response(status if identifier == "first" else 204)

    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(hub)) as client:
        def process(commands):
            agent.process_commands(client, SimpleNamespace(device_id="mac"), commands, tmp_path, None, None, None, None)

        process([command])
        clock[0] += agent.HEARTBEAT_SECONDS
        process([command, followup])
        clock[0] = 1000 + agent.RECEIPT_TTL - 1
        process([])
        clock[0] += 2
        process([])

    assert posted == (["first", "next", "first", "first"] if retry else ["first", "next"])
    assert write.call_count == 2
    if not retry:
        assert str(status) in caplog.text


def test_saved_unconfirmed_receipt_without_advertisement_uses_legacy_schema(tmp_path):
    agent.save_state(tmp_path / "command-receipts.json", {
        "saved": {"time": agent.time(), "reported": False, "result": {"ok": False, "code": "unconfirmed"}},
    })

    def hub(request):
        receipt = json.loads(request.content)
        assert set(receipt) == {"ok", "message"} and receipt["ok"] is False and receipt["message"]
        return httpx.Response(204)

    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(hub)) as client:
        agent.process_commands(client, SimpleNamespace(device_id="mac"), [], tmp_path, None, None, None, None)
    assert agent.load_state(tmp_path / "command-receipts.json", {})["saved"]["reported"] is True


def test_agent_scene_current_device_compare_and_command_result(tmp_path, monkeypatch):
    audio = CoreAudio.__new__(CoreAudio)
    state = {"volume": .30, "default": 12}
    audio.read = Mock(side_effect=lambda _, field, *_args: state["default"] if field == "dOut" else state["volume"])
    audio.write = Mock(side_effect=lambda *_args, **_kwargs: state.update(volume=.44))
    audio.property_settable = Mock(return_value=True)
    monkeypatch.setattr(scene_control.macos, "core_audio", lambda: audio)
    client = Mock()
    publisher, invalidate = Mock(), Mock()
    params = {"field": "percent", "expected": {"value": 30, "identity": "coreaudio:12"}, "value": 43}
    commands = [scene_command("read", "scene_read", {"field": "percent"}),
                scene_command("write", "scene_write", params)]
    inbox = agent.SceneInbox()
    monkeypatch.setattr(agent, "scene_now", lambda: 100)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 100)
    inbox.put_nowait(commands * 2)
    agent.process_commands(client, SimpleNamespace(device_id="mac"), inbox.get_nowait(), tmp_path, None, None,
                           publisher, None, invalidate, inbox)
    assert client.post.call_args_list[0].kwargs["json"]["value"] == {"value": 30, "identity": "coreaudio:12"}
    assert client.post.call_args_list[1].kwargs["json"]["value"] == {"value": 44, "identity": "coreaudio:12"}
    publisher.control.assert_called_once_with({"volume": {"percent": 44}})
    invalidate.assert_called_once()
    assert not scene_control.write(params)  # Volume drift.
    state.update(volume=.30, default=34)
    assert scene_control.write(params) == "audio_device_changed"
    audio.read.side_effect = [12, .30, 34]  # Default changes during native comparison.
    assert scene_control.write(params) == "audio_device_changed"
    assert audio.write.call_count == 1
    assert audio.write.call_args.args[0] == 12


@pytest.mark.parametrize("stdout, result", [
    ("paused\n", {"identity": "music/track-id", "value": "paused"}), ("skipped\n", False),
    ("playing\n", {"identity": "music/track-id", "value": "playing"}),
])
def test_scene_media_normalizes_stdout_and_passes_track_and_state(monkeypatch, stdout, result):
    invoke = Mock(return_value=stdout)
    monkeypatch.setattr(scene_control.playback, "javascript", invoke)
    wanted = result["value"] if result else "paused"
    before = "playing" if wanted == "paused" else "paused"
    params = {"field": "media", "expected": {"value": before, "identity": "music/track-id"}, "value": wanted}
    assert scene_control.write(params) == result
    assert invoke.call_args.args[1:] == ("scene", "music", before, "track-id", wanted)


def test_scene_media_passes_remaining_budget_and_reports_expired(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "scene_now", lambda: 105.75)
    monkeypatch.setattr(scene_clock, "scene_now", lambda: 105.75)
    invoke = Mock(return_value="expired\n")
    monkeypatch.setattr(scene_control.playback, "javascript", invoke)
    inbox = agent.SceneInbox()
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 105_000, 105, 105)
    params = {"field": "media", "expected": {"value": "playing", "identity": "music/track"}, "value": "paused"}
    inbox.put_nowait([scene_command("pause", "scene_write", params)])
    client = Mock()
    agent.process_commands(client, SimpleNamespace(device_id="mac"), inbox.get_nowait(), tmp_path, None, None,
                           None, None, scene_inbox=inbox)
    assert invoke.call_args.args[1:6] == ("scene", "music", "playing", "track", "paused")
    assert invoke.call_args.args[6:8] == ("250", "105750.0")
    assert client.post.call_args.kwargs["json"] == {"ok": False, "code": "expired"}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the JXA script on this host")
@pytest.mark.parametrize("expected, wanted", [("playing", "paused"), ("paused", "playing"), ("playing", "nextTrack")])
def test_jxa_uses_remaining_time_after_player_and_track_lookup(expected, wanted):
    fixture = """
let now = 100;
let wall = 100;
Date.now = () => wall;
const ObjC = {import() {}, bindFunction() {}};
const $ = {
    mach_continuous_time() { return String(now); },
    NSProcessInfo: {processInfo: {get systemUptime() { return now / 1000; }}},
    NSRunningApplication: {runningApplicationsWithBundleIdentifier() { return {count: 1}; }}
};
let state = process.argv[1];
let reads = 0;
const app = {
    running() { now += 70; return true; },
    currentTrack: {persistentID() { now += 60; return 'track'; }},
    playerState() { now += 60; wall -= 10000; reads++; return state; },
    play() { state = 'playing'; },
    pause() { state = 'paused'; },
    nextTrack() { state = 'nextTrack'; }
};
function Application(id) {
    return id === 'com.apple.Music' ? app : {playerState() { return 'stopped'; }};
}
"""
    verify = """
const action = process.argv[2];
const args = action === 'nextTrack' ? [action, '', ''] : ['scene', 'music', state, 'track', action];
console.log(JSON.stringify([run([...args, '100', '100', '1']), state]));
now = 400;
reads = 0;
console.log(JSON.stringify([run([...args, '200', '100', '1']), state, reads]));
console.log(JSON.stringify([run([...args, '450', '400', '1']) ?? action, state]));
"""
    result = subprocess.run([shutil.which("node"), "-e", fixture + scene_control.playback.MEDIA_SCRIPT + verify,
                             expected, wanted], capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert [json.loads(line) for line in result.stdout.splitlines() if line != scene_control.playback.SCENE_MEDIA_DISPATCHED] == [
        ["expired", expected], ["expired", expected, 0], [wanted, wanted],
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the JXA script on this host")
@pytest.mark.parametrize("before,wanted,mode,observation", [
    ("paused", "playing", "delayed", "playing"),
    ("playing", "paused", "delayed", "paused"),
    ("paused", "playing", "changed-track", "skipped"),
    ("paused", "playing", "expired", "unconfirmed"),
    ("paused", "playing", "transient-read", "playing"),
    ("playing", "paused", "failed-reads", "unconfirmed"),
    ("paused", "playing", "read-past-expiry", "unconfirmed"),
    ("paused", "playing", "pre-expired", "expired"),
    ("paused", "playing", "unchanged", "unconfirmed"),
])
def test_scene_polls_for_same_track_playback_readback(before, wanted, mode, observation):
    fixture = """
const [before, wanted, mode] = process.argv.slice(1);
let now = 0, setterCalls = 0, reads = 0;
const console = {log: (message) => process.stderr.write(message + '\\n')};
const ObjC = {import() {}, bindFunction() {}};
const $ = {
    mach_continuous_time: () => now,
    NSThread: {sleepForTimeInterval: seconds => { now += seconds * 1000; }},
    NSProcessInfo: {processInfo: {get systemUptime() { return now / 1000; }}},
    NSRunningApplication: {runningApplicationsWithBundleIdentifier: id => ({count: id === 'com.apple.Music' ? 1 : 0})}
};
const app = {
    running: () => true,
    currentTrack: {persistentID: () => mode === 'changed-track' && setterCalls ? 'other' : 'track'},
    playerState() {
        if (!setterCalls) return before;
        reads++;
        if (mode === 'failed-reads' || (mode === 'transient-read' && reads === 1)) throw Error("Transient read");
        if (mode === 'read-past-expiry') now += 800;
        return mode !== 'unchanged' && now >= 800 ? wanted : before;
    },
    play() { setterCalls++; },
    pause() { setterCalls++; }
};
const Application = () => app;
"""
    verify = """
const budget = mode === 'pre-expired' ? '0' : ['expired', 'read-past-expiry'].includes(mode) ? '250' : '2500';
const result = run(['scene', 'music', before, 'track', wanted, budget, '0', '1']);
process.stdout.write(JSON.stringify([result, now, reads, setterCalls]));
"""
    result = subprocess.run([shutil.which("node"), "-e", fixture + scene_control.playback.MEDIA_SCRIPT + verify,
                             before, wanted, mode], capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    observed, elapsed, reads, setters = json.loads(result.stdout)
    assert observed == observation
    assert setters == (0 if mode == "pre-expired" else 1)
    if mode == "delayed":
        assert reads > 1 and 800 <= elapsed < 2000
    if mode == "unchanged":
        assert elapsed == 2000


def test_media_read_timeout_after_dispatch_is_unconfirmed(monkeypatch):
    def invoke(*args, **kwargs):
        raise subprocess.TimeoutExpired("osascript", 5, stderr=scene_control.playback.SCENE_MEDIA_DISPATCHED.encode())

    monkeypatch.setattr(scene_control.playback, "javascript", invoke)
    with pytest.raises(scene_clock.SceneCommandRejected, match="unconfirmed"):
        scene_control.write({"field": "media", "expected": {"value": "playing", "identity": "music/track"},
                             "value": "paused"})


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires the macOS JXA bridge")
def test_jxa_can_read_the_same_mach_clock_as_python():
    probe = scene_control.playback.MEDIA_SCRIPT + "\nfunction run(args) { return expiry(args)(); }"
    for remaining, expected in ((5, "false"), (0, "true")):
        result = scene_control.playback.javascript(probe, *scene_clock.script_budget(lambda: remaining))
        assert result.strip() == expected


@pytest.mark.parametrize("wall_clock", [1, 2_000_000_000])
def test_scene_agent_rejects_launch_delivered_after_hub_deadline(tmp_path, monkeypatch, wall_clock):
    inbox = agent.SceneInbox()
    clock = Mock(return_value=100)
    monkeypatch.setattr(agent, "scene_now", clock)
    monkeypatch.setattr(agent, "time", lambda: wall_clock)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 100)
    keyboard = Mock(return_value=None)
    native = Mock(return_value=None)
    monkeypatch.setattr(agent, "execute_command", keyboard)
    monkeypatch.setattr(agent.native_bridge, "dispatch", native)
    client = Mock()
    config = SimpleNamespace(device_id="mac", server_url="https://hub.example")
    old_launch = scene_command("old-launch", "app_launch", {"app_id": "a" * 64})
    hotkey = scene_command("hotkey", "deck_keyboard", {"shortcut": "Cmd+A"}, generation=2)
    late_launch = scene_command("late-launch", "app_launch", old_launch["payload"], generation=2)
    inbox.put_nowait([old_launch])
    inbox.put_nowait([hotkey])
    clock.return_value = 105
    agent.process_commands(client, config, inbox.get_nowait(), tmp_path, None, None, None, None, scene_inbox=inbox)
    commands = inbox.get_nowait()
    agent.process_commands(client, config, commands, tmp_path, None, None, None, None, scene_inbox=inbox)
    clock.return_value = 106
    inbox.put_nowait([late_launch])  # The next scene sends no command with a newer generation.
    delayed = inbox.get_nowait()
    agent.process_commands(client, config, delayed, tmp_path, None, None, None, None, scene_inbox=inbox)
    agent.process_commands(client, config, delayed, tmp_path, None, None, None, None, scene_inbox=inbox)
    assert [post.kwargs["json"] for post in client.post.call_args_list] == [
        {"ok": False, "code": "stale"}, {"ok": True, "message": "已完成"}, {"ok": False, "code": "expired"},
    ]
    keyboard.assert_called_once()
    native.assert_not_called()


def test_scene_agent_rejects_previous_hub_between_current_hub_commands(tmp_path, monkeypatch):
    inbox = agent.SceneInbox()
    monkeypatch.setattr(agent, "scene_now", lambda: 100)
    native = Mock(return_value=None)
    monkeypatch.setattr(agent.native_bridge, "dispatch", native)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 100)
    client, config = Mock(), SimpleNamespace(device_id="mac")
    payload = {"app_id": "a" * 64}
    for command in (scene_command("current", "app_launch", payload),
                    scene_command("old", "app_launch", payload, generation=500, epoch="b" * 32),
                    scene_command("current-next", "app_launch", payload, generation=2)):
        inbox.put_nowait([command])
        agent.process_commands(client, config, inbox.get_nowait(), tmp_path, None, None, None, None, scene_inbox=inbox)
    assert [post.kwargs["json"].get("code", "ok") for post in client.post.call_args_list] == ["ok", "stale", "ok"]
    assert native.call_count == 2


def test_scene_clock_uses_min_rtt_and_rejects_without_an_offset(monkeypatch):
    inbox = agent.SceneInbox()
    clock = Mock(return_value=105)
    monkeypatch.setattr(agent, "scene_now", clock)
    command = scene_command("launch", "app_launch", {"app_id": "a" * 64})
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 103)
    inbox.put_nowait([command])
    no_offset, = inbox.get_nowait()
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 104_125, 104, 104.25)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 105_500, 104.5, 105.5)
    with pytest.raises(agent.SceneCommandRejected, match="expired"):
        inbox.check(no_offset)
    inbox.put_nowait([command])
    valid, = inbox.get_nowait()
    assert inbox.check(valid) == 1
    inbox.observe_hub("b" * 32, HUB_ZERO_MS + 105_750, 105.5, 106)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 106_000, 105, 106)
    with pytest.raises(agent.SceneCommandRejected, match="stale"):
        inbox.check(valid)
    assert inbox.epoch == "b" * 32


def test_scene_wake_expires_queued_work_and_rejects_pre_wake_exchange(monkeypatch):
    inbox = agent.SceneInbox()
    clock = Mock(return_value=100)
    monkeypatch.setattr(agent, "scene_now", clock)
    payload = {"app_id": "a" * 64}
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 100)
    inbox.put_nowait([scene_command("queued", "app_launch", payload)])
    clock.return_value = 101
    inbox.invalidate_clock(sleeping=True)
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 101_000, 101, 101)
    inbox.put_nowait([scene_command("asleep", "app_launch", payload)])
    clock.return_value = 102
    inbox.invalidate_clock()
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 102_000, 101, 102)
    inbox.put_nowait([scene_command("no-fresh-clock", "app_launch", payload)])
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 102_000, 102, 102)
    inbox.put_nowait([scene_command("fresh", "app_launch", payload, generation=2)])
    for _ in range(3):
        with pytest.raises(agent.SceneCommandRejected, match="expired"):
            inbox.check(inbox.get_nowait()[0])
    assert inbox.check(inbox.get_nowait()[0]) == 4


@pytest.mark.parametrize("failure", ["setter", "expired"])
def test_scene_agent_reports_partial_stereo_write_with_observed_channels(tmp_path, monkeypatch, failure):
    clock = Mock(return_value=100)
    monkeypatch.setattr(agent, "scene_now", clock)
    inbox = agent.SceneInbox()
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 100_000, 100, 100)
    levels = {1: .2, 2: .8}
    audio = CoreAudio.__new__(CoreAudio)

    def read(device, selector, scope, kind, element=0):
        if device == 1:
            return 12
        if selector != "volm" or element not in levels:
            raise AudioPropertyError("Property unavailable")
        return levels[element]

    def write(device, selector, level, *, scope, element):
        if element == 2:
            assert failure == "setter"
            raise AudioPropertyError("Channel setter failed")
        levels[element] = level.value
        if failure == "expired":
            clock.return_value = 106

    audio.read = read
    audio.write = write
    audio.property_settable = lambda *_: True
    monkeypatch.setattr(macos, "core_audio", lambda: audio)
    original = {"identity": "coreaudio:12", "value": {"1": 20, "2": 80}}
    params = {"field": "percent", "expected": original, "value": 60}
    inbox.put_nowait([scene_command("stereo", "scene_write", params)])
    client = Mock()
    agent.process_commands(client, SimpleNamespace(device_id="mac"), inbox.get_nowait(), tmp_path, None, None,
                           Mock(), None, scene_inbox=inbox)
    assert client.post.call_args.kwargs["json"] == {
        "ok": True, "message": "partial_audio_write", "value": {"identity": "coreaudio:12", "value": {"1": 60, "2": 80}},
    }


@pytest.mark.parametrize("action, params", [
    ("deck_keyboard", {"shortcut": "Cmd+A"}),
    ("audio_device_set", {"device_id": "usb"}),
    ("input_audio_device_set", {"device_id": "usb"}),
    ("media_next", {}),
    ("media_previous", {}),
    ("media_fallback", {}),
])
def test_scene_expiring_during_native_preparation_does_not_write(tmp_path, monkeypatch, action, params):
    clock = Mock(return_value=105)
    monkeypatch.setattr(agent, "scene_now", clock)
    monkeypatch.setattr(scene_clock, "scene_now", clock)
    inbox = agent.SceneInbox()
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 105_000, 105, 105)
    quick = None
    if action == "deck_keyboard":
        quartz, foundation = Mock(), Mock()
        libraries = iter((quartz, foundation))
        monkeypatch.setattr(desktop_input.c, "CDLL", lambda _: next(libraries))
        monkeypatch.setattr(desktop_input.keyboard_policy, "require_enabled", lambda: None)
        monkeypatch.setattr(desktop_input.keyboard_policy, "audit", lambda *_: setattr(clock, "return_value", 106))
        write = quartz.CGEventPost
    elif action.endswith("device_set"):
        monkeypatch.setattr(macos, "audio_tool", lambda: "SwitchAudioSource")

        def devices(*_):
            clock.return_value = 106
            return {"usb": ("USB Audio", "12")}

        monkeypatch.setattr(macos, "audio_devices", devices)
        monkeypatch.setattr(macos, "current_audio_device", lambda *_: "usb")
        monkeypatch.setattr(macos, "apple", Mock(return_value=""))
        write = Mock()
        monkeypatch.setattr(macos, "native", write)
    else:
        quick = QuickControls.__new__(QuickControls)
        quick.pool = nullcontext
        quick.running = lambda bundle: [Mock(processIdentifier=lambda: 17)] if bundle == "com.apple.Music" else []
        descriptor = Mock()
        write = descriptor.sendEventWithOptions_timeout_error_
        if action == "media_fallback":
            write.side_effect = ScriptError({"NSAppleScriptErrorNumber": -1743})
            action = "media_previous"
            script = Mock(return_value="expired")
            monkeypatch.setattr(macos, "javascript", script)
        else:
            write.return_value = (None, None)

        def prepare(*_):
            if write.side_effect is None:
                clock.return_value = 106
            return descriptor

        quick.descriptor = Mock()
        quick.descriptor.appleEventWithEventClass_eventID_targetDescriptor_returnID_transactionID_.side_effect = prepare

    client = Mock()
    config = SimpleNamespace(device_id="mac", server_url="https://hub.example")
    inbox.put_nowait([scene_command("expires", action, params)])
    agent.process_commands(client, config, inbox.get_nowait(), tmp_path, None, quick, Mock(), Mock(), scene_inbox=inbox)
    assert client.post.call_args.kwargs["json"] == {"ok": False, "code": "expired"}
    if write.side_effect is None:
        write.assert_not_called()
    else:
        assert script.call_args.args[1] == "previousTrack"
        assert script.call_args.args[-3] == "1000"


@pytest.mark.parametrize("action", ["appearance", "brightness", "brightness_probe", "dnd", "open_folder", "keep_awake"])
def test_scene_rechecks_after_native_preparation(tmp_path, monkeypatch, action):
    clock = Mock(return_value=105)
    monkeypatch.setattr(agent, "scene_now", clock)
    monkeypatch.setattr(scene_clock, "scene_now", clock)
    inbox = agent.SceneInbox()
    inbox.observe_hub(CURRENT_EPOCH, HUB_ZERO_MS + 105_000, 105, 105)

    def expire(value=None):
        clock.return_value = 106
        return value

    write = Mock(return_value="true")
    caffeinate = None
    if action == "appearance":
        desktop = native_mac.mac_desktop
        monkeypatch.setattr(desktop, "start_system_events", expire)
        monkeypatch.setattr(desktop, "apple", write)
        monkeypatch.setattr(desktop, "javascript", write, raising=False)
        params = {"mode": "toggle"}
    elif action.startswith("brightness"):
        display = native_mac.mac_display
        brightness = display.Brightness()
        identifier = "A94057A1-87AB-4142-9415-6C54B9BA11FB"
        monkeypatch.setattr(display, "_brightness", brightness)
        topology = ((19, identifier, True),)
        monkeypatch.setattr(display, "_display_topology", lambda: topology)
        output = display.BrightnessOutput("Panel", "internal", lambda: expire(.4), write, 1.0)
        if action == "brightness":
            brightness.topology, brightness.probe_after = topology, float("inf")
            brightness.outputs[identifier] = output
        else:
            monkeypatch.setattr(display, "_output", lambda *_: output)
        action = "brightness"
        params = {"display": identifier, "mode": "set", "value": 70}
    elif action == "dnd":
        desktop = native_mac.mac_desktop
        monkeypatch.setattr(desktop, "local_options", lambda: {"dnd_shortcut": "Focus"})
        monkeypatch.setattr(desktop, "read_dnd", lambda: expire(False))
        monkeypatch.setattr(desktop, "native", write)
        params = {"mode": "on"}
    elif action == "open_folder":
        inventory = native_mac.native_inventory
        monkeypatch.setattr(inventory, "Path", Mock(home=lambda: expire(tmp_path)))
        monkeypatch.setattr(native_mac.mac_desktop, "local_options", lambda: {})
        (tmp_path / "Downloads").mkdir()
        monkeypatch.setattr(inventory, "native", write)
        params = {"folder": "downloads"}
    else:
        caffeinate = macos.Caffeinate()
        caffeinate.process = Mock(poll=lambda: expire())
        write = caffeinate.process.terminate
        params = {"action": "off"}

    client = Mock()
    inbox.put_nowait([scene_command("expires", action, params)])
    agent.process_commands(client, SimpleNamespace(device_id="mac"), inbox.get_nowait(), tmp_path,
                           caffeinate, None, None, None, scene_inbox=inbox)
    assert client.post.call_args.kwargs["json"] == {"ok": False, "code": "expired"}
    write.assert_not_called()


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the JXA script on this host")
def test_jxa_appearance_rechecks_after_reading_dark_mode():
    fixture = """
let now = 100;
let dark = false;
const ObjC = {bindFunction() {}};
const $ = {mach_continuous_time: () => now};
const preferences = {
    get darkMode() { return () => { now += 80; return dark; }; },
    set darkMode(value) { dark = value; }
};
function Application() { return {appearancePreferences: preferences}; }
"""
    verify = """
console.log(JSON.stringify([run(['toggle', '100', '50', '1']), dark]));
console.log(JSON.stringify([run(['toggle', '100', String(now), '1']), dark]));
"""
    result = subprocess.run([shutil.which("node"), "-e", fixture + native_mac.mac_desktop.SCENE_APPEARANCE + verify],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert [json.loads(line) for line in result.stdout.splitlines()] == [["expired", False], [True, True]]


@pytest.mark.parametrize("transport", ["heartbeat", "stream"])
def test_scene_transport_samples_advertisement_before_queuing_commands(monkeypatch, transport):
    inbox, stopped = agent.SceneInbox(), Event()
    monkeypatch.setattr(agent, "scene_now", lambda: 100)
    command = scene_command("launch", "app_launch", {"app_id": "a" * 64})
    headers = {"X-Vitals-Scene-Epoch": CURRENT_EPOCH, "X-Vitals-Hub-Time-Ms": str(HUB_ZERO_MS + 100_000)}

    def hub(_):
        if transport == "stream":
            return httpx.Response(200, headers={**headers, "Content-Type": "text/event-stream"},
                                  text=f"event: command\ndata: {json.dumps(command)}\n\n")
        return httpx.Response(200, headers=headers, json={"commands": [command]})

    def client(**kwargs):
        return httpx.Client(base_url="http://hub", transport=httpx.MockTransport(hub), **kwargs)

    config = SimpleNamespace(device_id="mac", device_name="Mac", client=client)
    if transport == "stream":
        inbox.wake = stopped.set
        monkeypatch.setattr(stopped, "wait", lambda _: None)
        agent.listen_commands(config, stopped, inbox)
    else:
        monkeypatch.setattr(agent.keyboard_policy, "status", lambda: {})
        monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: False)
        with client() as session:
            agent.SnapshotPublisher(session, config, None, inbox)._post()
    delivered, = inbox.get_nowait()
    assert inbox.check(delivered) == 6


@pytest.mark.parametrize("field, scope, selector, elements", [
    ("input_percent", "inpt", "volm", (1, 2)),
    ("percent", "outp", "vmvc", (0,)),
    ("percent", "outp", "volm", (1, 2)),
])
def test_scene_volume_uses_hardware_selector_and_elements(field, scope, selector, elements, monkeypatch):
    audio = CoreAudio.__new__(CoreAudio)
    levels = {0: .35} if elements == (0,) else {1: .20, 2: .80}

    def read(device, prop, address_scope, kind, element=0):
        if device == 1:
            return 12
        if prop != selector or address_scope != scope or element not in levels:
            raise AudioPropertyError("Property unavailable")
        return levels[element]

    def write(device, prop, value, *, scope, element):
        assert device == 12 and prop == selector
        levels[element] = value.value

    audio.read = Mock(side_effect=read)
    audio.write = Mock(side_effect=write)
    audio.property_settable = Mock(return_value=True)
    monkeypatch.setattr(scene_control.macos, "core_audio", lambda: audio)
    original = scene_control.read(field)
    assert original["value"] == (35 if elements == (0,) else {"1": 20, "2": 80})
    if scope == "inpt":
        assert scene_control.macos.input_level() == 50
    params = {"field": field, "expected": original, "value": 60}
    applied = scene_control.write(params)
    assert applied == {**original, "value": 60 if elements == (0,) else {"1": 60, "2": 60}}
    assert [call.kwargs for call in audio.write.call_args_list] == [
        {"scope": scope, "element": element} for element in elements]
    assert scene_control.write({"field": field, "expected": applied, "value": original["value"]}) == original
    assert [round(level * 100) for level in levels.values()] == ([35] if elements == (0,) else [20, 80])


def test_mac_pasteboard_serializes_clear_and_set_in_autorelease_pool(monkeypatch):
    calls = []
    first_entered, second_started, release = Event(), Event(), Event()

    @contextmanager
    def pool():
        calls.append("pool open")
        yield
        calls.append("pool close")

    def write(text, _kind):
        calls.append(text)
        if text == "first":
            first_entered.set()
            assert release.wait(2)
        return True

    def second():
        second_started.set()
        transfer.write_mac(text="second")

    board = SimpleNamespace(clearContents=lambda: calls.append("clear"), setString_forType_=write)
    monkeypatch.setitem(sys.modules, "objc", SimpleNamespace(autorelease_pool=pool))
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(NSData=None))
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSPasteboard=Mock(generalPasteboard=lambda: board),
                                                               NSPasteboardTypePNG="png", NSPasteboardTypeString="text"))
    with ThreadPoolExecutor(max_workers=2) as pool_workers:
        first = pool_workers.submit(transfer.write_mac, text="first")
        assert first_entered.wait(2)
        other = pool_workers.submit(second)
        assert second_started.wait(2)
        release.set()
        first.result(timeout=2)
        other.result(timeout=2)
    assert calls == ["pool open", "clear", "first", "pool close", "pool open", "clear", "second", "pool close"]


@pytest.mark.parametrize("action,key,observed", [
    ("volume_set", "percent", 49), ("volume_mute", "muted", True),
    ("input_volume_set", "input_percent", 49), ("input_volume_mute", "input_muted", True),
])
@pytest.mark.parametrize("heartbeat_fails", [False, True])
def test_relative_audio_publishes_readback_before_success_receipt(tmp_path, monkeypatch, action, key, observed, heartbeat_fails):
    events = []
    setter = Mock(return_value={"volume": {key: observed}})
    monkeypatch.setattr(agent, "execute_command", setter)
    def report(request):
        events.append(("receipt", json.loads(request.content)["ok"]))
        return httpx.Response(204)
    def publish(reading):
        events.append(("observed", reading["volume"][key]))
        if heartbeat_fails and len(events) == 1:
            raise httpx.ConnectError("offline")
    publisher = SimpleNamespace(control=publish)
    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(report)) as client:
        agent.process_commands(client, SimpleNamespace(device_id="mac"), [{"id": "change", "action": action}],
                               tmp_path, None, None, publisher, None)
        # A user may have changed the device before a restarted worker retries.
        latest = False if key.endswith("muted") else 62
        sample = Mock(return_value=({"volume": {key: latest}}, set()))
        agent.process_commands(client, SimpleNamespace(device_id="mac"), [{"id": "change", "action": action}],
                               tmp_path, None, None, publisher, None, sample_volume_update=sample)
    assert events == [("observed", observed)] + ([("observed", latest)] if heartbeat_fails else []) + [("receipt", True)]
    setter.assert_called_once()
