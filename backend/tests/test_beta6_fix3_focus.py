from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.life import LifeStore, life_router
from backend.scratchpad import Scratchpad


def test_paused_conflict_can_resume_before_pending_legacy_import(tmp_path):
    store = LifeStore(Scratchpad(tmp_path).connect, timezone.utc)
    store.initialize()
    app = FastAPI()
    app.include_router(life_router(store, lambda: None))
    path = "/api/focus/timer"
    started = datetime.now(timezone.utc) - timedelta(minutes=5)
    legacy = dict(session_id=str(uuid4()), duration_s=900, started_at=started.isoformat(),
                  deadline=(started + timedelta(minutes=15)).isoformat(), label="Legacy session")

    with TestClient(app) as hub:
        def action(name, revision, **fields):
            result = hub.put(path, json=dict(action=name, revision=revision, **fields))
            assert result.status_code == 200
            return result.json()

        running = action("start", 0, duration_s=1800, label="Hub session")
        paused = action("pause", running["revision"])
        conflict = hub.put(path + "/migration", json={**legacy, "revision": paused["revision"]})
        assert conflict.status_code == 409
        assert conflict.json()["detail"] == paused
        resumed = action("resume", conflict.json()["detail"]["revision"])
        assert resumed["state"] == "running"
        assert (resumed["started_at"], resumed["label"]) == (running["started_at"], "Hub session")

        idle = action("stop", resumed["revision"])
        imported = hub.put(path + "/migration", json={**legacy, "revision": idle["revision"]})
        assert imported.status_code == 200
        assert imported.json()["state"] == "running"
        assert imported.json()["label"] == legacy["label"]
