import asyncio
from datetime import datetime, timezone
from hashlib import sha256

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from backend.tests.hostauth import pair_client
from backend.agents import AgentRegistry, EnrollmentRequest, Heartbeat, agents_router, require_agent_token
from backend.config import Settings
from backend.host_session import HostOnly, denied, host_router
from backend.scratchpad import RECEIPT_COOKIE, Scratchpad, scratchpad_router
from backend.screenshot import screenshot_router


def bearer(token):
    return {"Authorization": "Bearer " + token}


SHARED = bearer("enrollment-secret")
SNAPSHOT = {"name": "Laptop", "os": "macos", "timestamp": datetime.now(timezone.utc).isoformat()}


def hub(store):
    app = FastAPI()
    registry = AgentRegistry(store.connect)
    registry.restore_profiles()
    auth = require_agent_token(Settings(agents={"token": "enrollment-secret"}).agents)
    auth.install_error_handler(app)
    app.include_router(host_router())
    app.add_exception_handler(HostOnly, lambda request, exc: denied())
    app.include_router(screenshot_router(registry, auth, "windows"))
    app.include_router(agents_router(registry, auth))
    app.include_router(scratchpad_router(store, 1024, agents=registry, identify=lambda request:
        registry.receipt_identity(request.headers.get("X-Vitals-Device-Id"), request.cookies.get(RECEIPT_COOKIE))))
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))


@pytest.fixture
def store(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    return store


def enroll(client, device, kind="agent", name="Laptop", headers=SHARED):
    result = client.post(f"/api/agents/{device}/enroll", headers=headers, json={"kind": kind, "name": name})
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    return result.json()["device_token"]


def test_migration_legacy_binding_rotation_and_restart(store):
    # Only a persisted pre-upgrade snapshot qualifies for legacy authentication.
    import json
    with store.connect() as db:
        db.execute("INSERT INTO agent_profiles(device_id,snapshot,last_seen,receipt_session_hash) VALUES(?,?,?,?)",
                   ("a", json.dumps(SNAPSHOT), SNAPSHOT["timestamp"], sha256(b"old-cookie").hexdigest()))
    api = hub(store)
    migrated = AgentRegistry(store.connect)
    migrated.restore_profiles()
    assert migrated.receipt_identity("a", "old-cookie") is None
    with store.connect() as db:
        assert db.execute("SELECT receipt_session_hash FROM agent_profiles WHERE device_id='a'").fetchone()[0] is None
    path = "/api/agents/a"
    assert api.post(path + "/heartbeat", headers=SHARED, json=SNAPSHOT).status_code == 200
    assert api.post(path + "/receipt-code", headers=SHARED).status_code == 401
    first = enroll(api, "a")
    assert api.post(path + "/heartbeat", headers=bearer(first), json=SNAPSHOT).status_code == 200
    payload = {"kind": "agent", "name": "A"}
    assert api.post(path + "/enroll", headers=SHARED, json=payload).status_code == 401
    assert api.post("/api/agents/b/enroll", headers=bearer(first), json=payload).status_code == 401
    assert api.post("/api/agents/b/heartbeat", headers=bearer(first), json=SNAPSHOT).status_code == 401
    assert api.post("/api/agents/b/heartbeat", headers=SHARED, json=SNAPSHOT).status_code == 401
    assert api.post(path + "/heartbeat", headers=SHARED, json=SNAPSHOT).json()["code"] == "device_token_required"
    second = enroll(api, "a", headers=bearer(first))
    assert first != second
    with store.connect() as db:
        row = db.execute("SELECT * FROM agent_profiles WHERE device_id='a'").fetchone()
        assert row["device_token_hash"] == sha256(second.encode()).hexdigest()
        assert first not in tuple(row) and second not in tuple(row)
    api = hub(store)
    assert api.post(path + "/heartbeat", headers=bearer(first), json=SNAPSHOT).status_code == 401
    assert api.post(path + "/heartbeat", headers=bearer(second), json=SNAPSHOT).status_code == 200


def test_viewer_deliveries_without_metrics_and_host_revocation(store):
    api = hub(store)
    token = enroll(api, "win", "viewer", "Office PC")
    other = enroll(api, "mac")
    assert api.get("/api/agents").json()["devices"] == []
    assert {"device_id": "win", "name": "Office PC"} in api.get("/api/scratchpad/recipients").json()
    path = "/api/agents/win"
    assert api.post(path + "/heartbeat", headers=bearer(token), json=SNAPSHOT).status_code == 403
    for headers in (SHARED, bearer(other), {}):
        assert api.post(path + "/receipt-code", headers=headers).status_code == 401
    code = api.post(path + "/receipt-code", headers=bearer(token)).json()["code"]
    redeem = "/api/scratchpad/device-session"
    assert api.post(redeem, json={"target": "mac", "code": code}).status_code == 403
    assert api.post(redeem, json={"target": "win", "code": code}).status_code == 204
    assert api.post(redeem, json={"target": "win", "code": code}).status_code == 403
    item = store.add_text("Receipt-only delivery")["id"]
    assert api.post(f"/api/scratchpad/{item}/deliveries", json={"target": "win"}).status_code == 201
    session = api.cookies.get(RECEIPT_COOKIE)
    api = hub(store)
    api.cookies.set(RECEIPT_COOKIE, session)
    claimed = {"X-Vitals-Device-Id": "win"}
    inbox = api.get("/api/scratchpad", headers=claimed).json()[0]["incoming"]
    assert inbox[0]["delivered_at"]
    assert api.post(f"/api/scratchpad/{item}/deliveries/open", json={"ids": [inbox[0]["id"]]},
                    headers=claimed).status_code == 204
    unused = api.post(path + "/receipt-code", headers=bearer(token)).json()["code"]
    denial = api.delete(path + "/token")
    assert denial.status_code == 403 and denial.json()["code"] == "host_only"
    pair_client(api.app, api)
    assert api.delete(path + "/token", headers={"X-Forwarded-For": "100.64.0.1"}).status_code == 403
    assert api.delete(path + "/token").status_code == 204
    assert api.post(redeem, json={"target": "win", "code": unused}).status_code == 403
    assert "X-Vitals-Device-Id" not in api.get("/api/scratchpad", headers=claimed).headers
    for headers in (SHARED, bearer(token)):
        assert api.post(path + "/receipt-code", headers=headers).status_code == 403
        assert api.post(path + "/heartbeat", headers=headers, json=SNAPSHOT).json()["code"] == "device_revoked"
    unpaired = hub(store)
    assert unpaired.post(path + "/enroll", headers=SHARED, json={"kind": "viewer", "name": "A"}).status_code == 403
    assert all(row["device_id"] != "win" for row in api.get("/api/scratchpad/recipients").json())
    assert enroll(api, "win", "viewer") != token


def test_rotation_disconnects_existing_command_stream_and_discards_old_codes(store):
    registry = AgentRegistry(store.connect)
    registry.restore_profiles()
    payload = EnrollmentRequest(kind="agent", name="Studio")
    first = registry.enroll("studio", payload)
    digest = sha256(first.encode()).hexdigest()
    registry.heartbeat("studio", Heartbeat.model_validate(SNAPSHOT), token_hash=digest)
    code = registry.issue_receipt_code("studio", digest)

    async def check_stream():
        listener = registry.stream("studio", digest)
        assert await anext(listener) == b": connected\n\n"
        waiting = asyncio.create_task(anext(listener))
        await asyncio.sleep(0)
        await asyncio.to_thread(registry.enroll, "studio", payload, digest)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(waiting, 1)

    asyncio.run(check_stream())
    with pytest.raises(HTTPException) as denied:
        registry.redeem_receipt_code("studio", code)
    assert denied.value.status_code == 403


def test_sibling_router_enforces_device_binding_after_agent_router_is_mounted(store):
    api = hub(store)
    token = enroll(api, "studio")
    other = enroll(api, "other")
    path = "/api/agents/studio/commands/00000000-0000-0000-0000-000000000001/screenshot/start"
    assert api.post(path, headers=bearer(token)).status_code == 404  # No outstanding capture.
    assert api.post(path, headers=bearer(other)).status_code == 401
    assert api.post(path, headers=SHARED).json()["code"] == "device_token_required"
