import asyncio
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import focus_timer
from backend.life import LifeStore, life_router
from backend.scratchpad import Scratchpad


PATH = "/api/focus/timer"


@pytest.fixture
def store(tmp_path):
    life = LifeStore(Scratchpad(tmp_path).connect, timezone.utc)
    life.initialize()
    return life


@pytest.fixture
def api(store):
    app = FastAPI()
    app.include_router(life_router(store, lambda: None))
    with TestClient(app) as client:
        yield client


@pytest.fixture
def clock(monkeypatch):
    now = [1_800_000_000]
    monkeypatch.setattr(focus_timer, "time", SimpleNamespace(time=lambda: now[0]))
    return now


def legacy(start):
    return dict(session_id=str(uuid4()), revision=0, duration_s=900,
                started_at=datetime.fromtimestamp(start, timezone.utc).isoformat(),
                deadline=datetime.fromtimestamp(start + 900, timezone.utc).isoformat())


@pytest.mark.parametrize("skew", [10, 300, 301])
def test_future_clock_import_and_retry(api, clock, skew):
    record = legacy(clock[0] + skew)
    response = api.put(PATH + "/migration", json=record)
    if skew > 300:
        assert response.status_code == 422
        clock[0] += 1
        response = api.put(PATH + "/migration", json=record)
    assert response.status_code == 200
    assert response.json()["remaining_s"] == 900
    assert datetime.fromisoformat(response.json()["started_at"]).timestamp() == clock[0]


def test_only_known_migration_id_acknowledged_even_after_stop(api, clock):
    record = legacy(clock[0])
    assert api.put(PATH + "/migration", json=record).status_code == 200
    unrelated = api.put(PATH + "/migration", json={**record, "session_id": str(uuid4()), "revision": 1})
    assert unrelated.status_code == 409
    assert "imported_session_id" not in unrelated.json()["detail"]
    for state in ["running", "idle"]:
        duplicate = api.put(PATH + "/migration", json=record)
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["imported_session_id"] == record["session_id"]
        assert duplicate.json()["detail"]["state"] == state
        if state == "running":
            assert api.put(PATH, json=dict(action="stop", revision=1)).status_code == 200
    assert api.get(PATH).json()["revision"] == 2


def test_paused_start_resumes_or_atomically_replaces(api, store, clock):
    def action(name, revision, **kwargs):
        return api.put(PATH, json=dict(action=name, revision=revision, **kwargs))

    first = action("start", 0, duration_s=900, label="First").json()
    clock[0] += 20
    action("pause", 1)
    same = action("start", 2, duration_s=900).json()
    assert (same["remaining_s"], same["label"], same["started_at"]) == (880, "First", first["started_at"])
    paused = action("pause", 3).json()
    stale = action("start", 3, duration_s=2700)
    assert stale.status_code == 409 and stale.json()["detail"] == paused
    fresh = action("start", 4, duration_s=2700, label="Second").json()
    assert (fresh["revision"], fresh["state"], fresh["duration_s"], fresh["remaining_s"]) == (5, "running", 2700, 2700)
    assert fresh["label"] == "Second" and fresh["started_at"] != first["started_at"]
    assert store.focus()["items"] == []


def test_locked_startup_recovers_deadline_and_completes_without_a_request(store):
    async def scenario():
        await store.timer.update(focus_timer.TimerAction(action="start", revision=0, duration_s=2), "web")
        loop = asyncio.get_running_loop()
        blocked = asyncio.Event()

        @contextmanager
        def connect():
            with store.connect() as db:
                db.execute("PRAGMA busy_timeout=0")
                try:
                    yield db
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                        loop.call_soon_threadsafe(blocked.set)
                    raise

        recovered = LifeStore(connect, store.zone).timer
        frames = asyncio.Queue()
        stream = asyncio.create_task(recovered.stream(frames.put))
        with store.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            worker = asyncio.create_task(recovered.run())
            try:
                await asyncio.wait_for(blocked.wait(), 3)
                writer.rollback()
                frame = await asyncio.wait_for(frames.get(), 6)
                assert frame["state"] == "idle" and frame["revision"] == 2
                assert not worker.done() and recovered.deadline is None
            finally:
                worker.cancel()
                stream.cancel()
                await asyncio.gather(worker, stream, return_exceptions=True)

    asyncio.run(scenario())
    assert len(store.focus()["items"]) == 1


def test_paused_legacy_session_resumes_once(api, clock):
    saved = {**legacy(clock[0] - 10), "deadline": None, "remaining_s": 82.125, "label": "Reading"}
    imported = api.put(PATH + "/migration", json=saved).json()
    assert (imported["state"], imported["remaining_s"], imported["label"]) == ("paused", 82.125, "Reading")
    assert api.put(PATH + "/migration", json=saved).json()["detail"]["imported_session_id"] == saved["session_id"]
    resumed = api.put(PATH, json={"action": "resume", "revision": imported["revision"]}).json()
    assert resumed["state"] == "running" and resumed["remaining_s"] == 82.125
