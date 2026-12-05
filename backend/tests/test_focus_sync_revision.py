import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.focus_timer import FocusTimer
from backend.life import LifeStore
from backend.main import create_app
from backend.monitor import Monitor
from backend.scratchpad import Scratchpad


def test_serve_viewer_can_read_and_control_focus_without_host_or_device_credentials(tmp_path, monkeypatch):
    dns = "hub.example.ts.net"
    origin = f"https://{dns}"
    status = {"logged_in": True, "serve_enabled": True, "dns_name": dns, "ip_addresses": ["100.64.1.1"]}
    monkeypatch.setattr("backend.main.tailscale_candidates", lambda: ())
    monkeypatch.setattr("backend.main.tailscale_status", lambda *_: (None, status))
    monkeypatch.setattr("backend.main.HostFeatures.info", AsyncMock(return_value={}))
    LifeStore(Scratchpad(tmp_path).connect, ZoneInfo("UTC")).initialize()
    app = create_app(Settings(), data_dir=tmp_path)

    async def serve(scope, receive, send):
        await app({**scope, "scheme": "http", "server": ("127.0.0.1", 3993)}, receive, send)

    viewer = TestClient(serve, base_url=origin, client=("127.0.0.1", 51000), headers={
        "Origin": origin, "X-Forwarded-Proto": "https", "X-Forwarded-For": "100.64.1.2",
    })
    path = "/api/focus/timer"
    assert viewer.get(path).raise_for_status().json()["state"] == "idle"
    assert viewer.get("/api/setup/config").json()["code"] == "host_only"
    for revision, (action, expected) in enumerate([
        ("start", "running"), ("pause", "paused"), ("resume", "running"), ("stop", "idle"),
    ]):
        info = viewer.get("/api/system/info").raise_for_status().json()
        assert info["host_session"] is False and info["focus_revision"] == revision
        body = {"action": action, "revision": revision}
        if action == "start":
            body["duration_s"] = 1500
        snapshot = viewer.put(path, json=body).raise_for_status().json()
        assert snapshot["state"] == expected and snapshot["revision"] == revision + 1


def test_metrics_advertise_committed_focus_revision_without_timer_queries(tmp_path, monkeypatch):
    store = Scratchpad(tmp_path)
    LifeStore(store.connect, ZoneInfo("UTC")).initialize()
    app = create_app(Settings(), data_dir=tmp_path, config_path=tmp_path / "settings.json",
                     tailnet_listeners={"100.64.1.1"})
    monitor = app.state.monitor = Monitor(Settings())
    endpoint = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/ws/metrics")

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=("100.64.1.2", 8000))
        async with httpx.AsyncClient(transport=transport, base_url="http://100.64.1.1:3993") as api:
            for revision, action in enumerate(("start", "pause")):
                response = await api.put("/api/focus/timer", json={"action": action, "revision": revision})
                assert response.status_code == 200
        restored = LifeStore(store.connect, ZoneInfo("UTC"))
        restored.initialize()
        assert restored.timer.revision == 2

        def unexpected_query(*args):
            raise AssertionError("metrics frame queried the timer")
        monkeypatch.setattr(FocusTimer, "transact", unexpected_query)
        sample = {"timestamp": "2026-12-04T12:00:00Z", "cpu": {}, "memory": {}, "gpus": []}
        monitor.publish(sample)
        frames = asyncio.Queue()
        stop = asyncio.Event()

        async def receive():
            await stop.wait()
            return {"type": "websocket.disconnect"}

        socket = SimpleNamespace(app=app, accept=AsyncMock(), receive=receive, send_json=frames.put)
        task = asyncio.create_task(endpoint(socket))
        try:
            for _ in range(2):
                assert await asyncio.wait_for(frames.get(), 2) == {**sample, "focus_revision": 2}
                monitor.publish(sample)
            assert "focus_revision" not in sample
        finally:
            stop.set()
            await asyncio.wait_for(task, 2)

    asyncio.run(scenario())
