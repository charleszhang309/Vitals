import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx

from backend.config import Settings
from backend.focus_timer import FocusTimer
from backend.life import LifeStore
from backend.main import create_app
from backend.monitor import Monitor
from backend.scratchpad import Scratchpad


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
