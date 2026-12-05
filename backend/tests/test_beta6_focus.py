import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import focus_timer
from backend.config import Settings
from backend.life import LifeStore, TimerAction, life_router
from backend.main import create_app
from backend.monitor import Monitor
from backend.scratchpad import Scratchpad


PATH = "/api/focus/timer"


@pytest.fixture
def store(tmp_path):
    scratch = Scratchpad(tmp_path)
    life = LifeStore(scratch.connect, ZoneInfo("UTC"))
    life.initialize()
    return life


def client(store):
    app = FastAPI()
    app.include_router(life_router(store, lambda: None))
    return TestClient(app, client=("100.64.1.2", 8000))


def test_actions_conflicts_restart_and_single_history_row(store, monkeypatch):
    now = datetime.now(timezone.utc).timestamp()
    monkeypatch.setattr(focus_timer, "time", SimpleNamespace(time=lambda: now))
    api = client(store)

    def put(action, rev, **extra):
        return api.put(PATH, json=dict(action=action, revision=rev, **extra))

    initial = api.get(PATH).json()
    assert initial == dict(state="idle", revision=0, duration_s=1800, remaining_s=1800, label=None,
                           updated_by=None, started_at=None)
    assert put("start", 0, duration_s=10801).status_code == 422
    first = put("start", 0, duration_s=120, label="Before planning").json()
    assert first["updated_by"] == "100.64.1.2"
    now += 30
    paused = put("pause", 1).json()
    assert paused["state"] == "paused" and paused["remaining_s"] == 90
    stale = put("stop", 1)
    assert stale.status_code == 409 and stale.json()["detail"] == paused
    now += 600
    api = client(LifeStore(store.connect, store.zone))
    assert api.get(PATH).json() == paused
    assert put("extend", 2, duration_s=60).json()["remaining_s"] == 150
    assert put("resume", 3).json()["started_at"] == first["started_at"]
    assert put("extend", 4, duration_s=60).json()["duration_s"] == 240
    now += 100
    api = client(LifeStore(store.connect, store.zone))
    assert api.get(PATH).json()["remaining_s"] == 110
    now += 120
    stale = put("pause", 5)
    assert stale.status_code == 409 and stale.json()["detail"]["state"] == "idle"
    assert api.get(PATH).json()["revision"] == 6
    with store.connect() as db:
        rows = db.execute("SELECT * FROM focus_sessions").fetchall()
    assert len(rows) == 1
    assert (rows[0]["label"], rows[0]["started_at"], rows[0]["duration_minutes"]) == ("Before planning", first["started_at"], 4)
    assert datetime.fromisoformat(rows[0]["completed_at"]).timestamp() == pytest.approx(now - 10, abs=0.001, rel=0)


def test_migration_preserves_deadline_and_identity_and_cannot_resurrect_a_stopped_session(store):
    api = client(store)
    now = datetime.now(timezone.utc).timestamp()
    def stamp(offset):
        return datetime.fromtimestamp(now + offset, timezone.utc).isoformat()
    legacy = dict(revision=0, session_id=str(uuid4()), started_at=stamp(-120), deadline=stamp(45),
                  duration_s=120, label="Planning")
    migrated = api.put(PATH + "/migration", json=legacy).json()
    assert 40 < migrated["remaining_s"] <= 45 and migrated["duration_s"] == 120
    assert migrated["started_at"] == legacy["started_at"] and migrated["label"] == legacy["label"]
    assert api.put(PATH + "/migration", json={**legacy, "revision": 1}).status_code == 409
    stopped = api.put(PATH, json=dict(action="stop", revision=1)).json()
    assert stopped["state"] == "idle"
    assert api.put(PATH + "/migration", json={**legacy, "revision": 2}).status_code == 409
    assert store.focus()["items"] == []
    expired = {**legacy, "revision": 2, "session_id": str(uuid4()), "deadline": stamp(-1)}
    assert api.put(PATH + "/migration", json=expired).json()["updated_by"] == "timer"
    with store.connect() as db:
        assert db.execute("SELECT id FROM focus_sessions").fetchone()[0] == expired["session_id"]


def test_due_worker_completes_without_clients_and_sleeps_when_idle(store):
    async def scenario():
        await store.timer.update(TimerAction(action="start", duration_s=1, revision=0), "web")
        # A freshly started hub recovers the deadline directly from disk.
        timer = LifeStore(store.connect, store.zone).timer
        frames = asyncio.Queue()
        stream = asyncio.create_task(timer.stream(frames.put))
        worker = asyncio.create_task(timer.run())
        try:
            done = await asyncio.wait_for(frames.get(), timeout=4)
            assert done["type"] == "focus_timer" and done["state"] == "idle"
            assert done["revision"] == 2 and timer.deadline is None
            assert (await timer.update())["revision"] == 2
            assert frames.empty()
        finally:
            worker.cancel()
            stream.cancel()
            await asyncio.gather(worker, stream, return_exceptions=True)
    asyncio.run(scenario())
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM focus_sessions").fetchone()[0] == 1


def test_metrics_socket_pushes_winning_concurrent_write_without_a_metric_sample(store, tmp_path):
    app = create_app(Settings(host="0.0.0.0"), data_dir=tmp_path, config_path=tmp_path / "settings.json",
                     tailnet_listeners={"100.64.1.1"})
    app.state.monitor = Monitor(Settings())
    endpoint = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/ws/metrics")

    async def scenario():
        frames = asyncio.Queue()
        disconnected = asyncio.Event()
        async def receive():
            await disconnected.wait()
            return {"type": "websocket.disconnect"}
        socket = SimpleNamespace(app=app, accept=AsyncMock(), receive=receive, send_json=frames.put)
        task = asyncio.create_task(endpoint(socket))
        try:
            transport = httpx.ASGITransport(app=app, client=("100.64.1.2", 8000))
            async with httpx.AsyncClient(transport=transport, base_url="http://100.64.1.1:3993") as api:
                results = await asyncio.gather(*(api.put(PATH, json=dict(action="start", revision=0, label=label))
                                                 for label in ("first", "second")))
            assert sorted(r.status_code for r in results) == [200, 409]
            winner = next(r.json() for r in results if r.status_code == 200)
            assert next(r.json()["detail"]["label"] for r in results if r.status_code == 409) == winner["label"]
            frame = await asyncio.wait_for(frames.get(), timeout=1)
            assert (frame["type"], frame["label"], frame["revision"]) == ("focus_timer", winner["label"], 1)
        finally:
            disconnected.set()
            await asyncio.wait_for(task, timeout=2)
    asyncio.run(scenario())
