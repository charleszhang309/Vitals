from pathlib import Path
from unittest.mock import Mock
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from mac_agent.agent import process_commands
from mac_agent import screenshot
from mac_agent.screenshot import ScreenRecordingDenied, capture_mac


@pytest.mark.parametrize("allowed", [False, True])
def test_screen_capture_permission_cli_prompts_only_for_the_request(monkeypatch, capsys, allowed):
    preflight = Mock(return_value=False)
    request = Mock(return_value=allowed)
    graphics = SimpleNamespace(
        CGPreflightScreenCaptureAccess=preflight,
        CGRequestScreenCaptureAccess=request,
    )
    monkeypatch.setattr(screenshot.ctypes, "CDLL", lambda _: graphics)

    monkeypatch.setattr(screenshot.sys, "argv", ["vitals-hub", "--screen-capture-status"])
    screenshot.permission_main()
    assert capsys.readouterr().out == '{"allowed": false}\n'
    with pytest.raises(ScreenRecordingDenied):
        capture_mac()
    request.assert_not_called()

    monkeypatch.setattr(screenshot.sys, "argv", ["vitals-hub", "--request-screen-capture"])
    screenshot.permission_main()
    assert capsys.readouterr().out == ('{"allowed": true}\n' if allowed else '{"allowed": false}\n')
    request.assert_called_once_with()


def test_native_mac_capture_uses_fixed_primary_display_png_arguments(monkeypatch):
    captured = []

    def run(args, **options):
        captured.extend(args)
        assert options["timeout"] == 5
        Path(args[-1]).touch()
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr("mac_agent.screenshot.screen_recording_allowed", lambda: True)
    monkeypatch.setattr("mac_agent.screenshot.subprocess.run", run)
    with pytest.raises(RuntimeError, match="Mac 当前无法截图"):
        capture_mac()
    assert captured[:-1] == ["/usr/sbin/screencapture", "-x", "-m", "-t", "png"]
    assert Path(captured[-1]).suffix == ".png"
    assert not Path(captured[-1]).exists()


def test_screenshot_upload_is_ephemeral_and_requires_an_active_command(tmp_path, monkeypatch):
    command = {"id": str(uuid4()), "action": "screenshot", "payload": {}}
    route = f"/api/agents/macbook/commands/{command['id']}/screenshot"
    seen = []
    starts = iter([204, 409])

    def hub(request):
        assert request.headers["authorization"] == "Bearer token"
        seen.append(request.url.path)
        if request.url.path == route + "/start":
            return httpx.Response(next(starts))
        assert request.url.path == route
        assert request.headers["content-type"] == "image/webp"
        assert request.content == b"fixture"
        return httpx.Response(204)

    monkeypatch.setattr("mac_agent.agent.capture_mac", lambda: ("image/webp", b"fixture"))
    with httpx.Client(transport=httpx.MockTransport(hub), base_url="https://hub.example",
                      headers={"Authorization": "Bearer token"}) as client:
        process_commands(client, SimpleNamespace(device_id="macbook"), [
            {**command, "payload": {"flags": "-i"}}, command, command,
        ], tmp_path, None, None, None, None)
    assert seen == [route + "/start", route, route + "/start"]
    assert not (tmp_path / "command-receipts.json").exists()


def test_screenshot_permission_error_reports_only_the_error_code(tmp_path, monkeypatch):
    command = {"id": str(uuid4()), "action": "screenshot", "payload": {}}
    route = f"/api/agents/macbook/commands/{command['id']}/screenshot"
    seen = []

    def hub(request):
        seen.append(request.url.path)
        assert not request.content
        return httpx.Response(204)

    def denied():
        raise ScreenRecordingDenied()

    monkeypatch.setattr("mac_agent.agent.capture_mac", denied)
    with httpx.Client(transport=httpx.MockTransport(hub), base_url="https://hub.example") as client:
        process_commands(client, SimpleNamespace(device_id="macbook"), [command], tmp_path, None, None, None, None)
    assert seen == [route + "/start", route + "/error/permission"]
    assert not (tmp_path / "command-receipts.json").exists()


def test_compression_keeps_portrait_pixels_and_retries_only_above_six_mib(monkeypatch):
    calls = []
    assert screenshot.MAX_BYTES == 6 * 1024 * 1024
    from PIL import features
    monkeypatch.setattr(features, "check", lambda codec: codec == "webp")

    def encode(image, stream, codec, **options):
        assert image.size == (400, 800)
        assert not image.info
        calls.append((codec, options))
        if len(calls) == 1:
            stream.seek(screenshot.MAX_BYTES)
        stream.write(b"x")

    monkeypatch.setattr(Image.Image, "save", encode)
    with Image.new("RGB", (400, 800)) as image:
        image.info["comment"] = "private"
        assert screenshot.compress_screen(image) == ("image/webp", b"x")
    assert calls == [("WEBP", {"quality": q, "method": 6}) for q in (88, 72)]
