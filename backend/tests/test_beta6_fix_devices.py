from io import BytesIO
import json
from queue import Queue
from threading import Lock
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from backend.agents import AgentRegistry, EnrollmentRequest, agents_router, require_agent_token
from backend.backup import Backups
from backend.config import Settings
from backend.scratchpad import Scratchpad


def test_restore_uses_live_credentials_at_restart(tmp_path):
    store = Scratchpad(tmp_path / "hub")
    store.initialize()
    agents = AgentRegistry(store.connect)
    agents.restore_profiles()
    agent = EnrollmentRequest(kind="agent", name="Studio")
    old_token = agents.enroll("studio", agent)
    revoked = agents.enroll("retired", agent)
    with store.connect() as db:
        db.execute("CREATE TABLE todos(id INTEGER PRIMARY KEY, title TEXT, day TEXT, done INTEGER)")
        db.execute("CREATE TABLE habits(id INTEGER PRIMARY KEY, title TEXT)")
        db.execute("UPDATE agent_profiles SET alias='Archived alias' WHERE device_id='studio'")
    archive = BytesIO()
    with ZipFile(archive, "w") as zipped:
        zipped.write(store.database, "app.db")
    archive.seek(0)
    backups = Backups(store, store.database.parent, Lock())
    backups.stage(archive)

    # These changes postdate the archive and its staging.
    current = agents.enroll("studio", agent, host=True)
    agents.revoke("retired")
    agents.enroll("removed-later", agent)
    agents.revoke("removed-later")
    viewer = agents.enroll("office", EnrollmentRequest(kind="viewer", name="Office"))

    with backups.restore_on_startup():
        restored = AgentRegistry(store.connect)
        restored.restore_profiles()
        auth = require_agent_token(Settings(agents={"token": "shared"}).agents)
        app = FastAPI()
        auth.install_error_handler(app)
        app.include_router(agents_router(restored, auth))
        snapshot = {"name": "Studio", "os": "macos", "timestamp": "2026-12-01T00:00:00Z"}
        with TestClient(app) as api:
            def heartbeat(device, token):
                return api.post(f"/api/agents/{device}/heartbeat", json=snapshot,
                                headers={"Authorization": f"Bearer {token}"})

            for device in ("studio", "office"):
                denied = heartbeat(device, "shared")
                assert denied.status_code == 401 and denied.json()["code"] == "device_token_required"
            assert heartbeat("studio", old_token).status_code == 401
            for device in ("retired", "removed-later"):
                assert heartbeat(device, "shared").json()["code"] == "device_revoked"
            assert heartbeat("retired", revoked).status_code == 403
            assert heartbeat("studio", current).status_code == 200
            assert heartbeat("office", viewer).status_code == 403
            assert api.post("/api/agents/office/receipt-code",
                            headers={"Authorization": f"Bearer {viewer}"}).status_code == 200
            assert restored.aliases()["studio"] == "Archived alias"
            restored.flush_profiles()
            with store.connect() as db:
                before = tuple(db.execute("SELECT snapshot,last_seen,device_token_hash FROM agent_profiles "
                                          "WHERE device_id='studio'").fetchone())
            assert before[0] and before[1] and before[2]
            assert api.post("/api/agents/studio/receipt-code",
                            headers={"Authorization": f"Bearer {current}"}).status_code == 200
            with store.connect() as db:
                assert tuple(db.execute("SELECT snapshot,last_seen,device_token_hash FROM agent_profiles "
                                        "WHERE device_id='studio'").fetchone()) == before


def test_stream_reconnects_after_token_save_error(tmp_path, monkeypatch):
    from mac_agent import agent, api

    stale, fresh = "s" * 43, "f" * 43
    path = tmp_path / "agent-settings"
    path.write_text(json.dumps({"server_url": "https://hub.test", "device_id": "studio", "token": "shared",
                                "device_token": stale, "device_token_scope": ["https://hub.test", "studio"]}),
                    encoding="utf-8")
    monkeypatch.setattr(api.socket, "getaddrinfo", lambda *args, **kwargs: [(0, 0, 0, "", ("100.64.0.7", 443))])

    def respond(request):
        if request.url.path.endswith("/enroll"):
            return httpx.Response(200, json={"device_token": fresh})
        if request.headers["Authorization"] == "Bearer " + stale:
            return httpx.Response(401, headers={"X-Vitals-Pairing": "device_not_enrolled"})
        assert request.headers["Authorization"] == "Bearer " + fresh
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              text='event: command\ndata: {"id":"next"}\n\n')

    monkeypatch.setattr(api.Config, "client", lambda config, timeout=5, **kwargs: httpx.Client(
        base_url=config.server_url, auth=config.auth, transport=httpx.MockTransport(respond)))
    real_save = api.save_state
    attempts = 0

    def flaky_save(path, data):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise OSError("disk unavailable")
        real_save(path, data)

    monkeypatch.setattr(api, "save_state", flaky_save)
    waits = []

    class StopAfterThreeConnections:
        def is_set(self):
            return len(waits) >= 3

        def wait(self, seconds):
            waits.append(seconds)

    inbox = Queue()
    agent.listen_commands(api.Config.load(path), StopAfterThreeConnections(), inbox)
    assert waits == [agent.STREAM_BACKOFF[0], agent.STREAM_BACKOFF[1], agent.STREAM_BACKOFF[0]]
    # fix2-native R7 persists each hub/device credential separately.
    assert api.Config.load(path).auth.token == fresh
    assert inbox.get_nowait() == [{"id": "next"}]
