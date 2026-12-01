import asyncio
from datetime import datetime, timezone
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agents import AgentRegistry, Heartbeat, agents_router
from backend.config import Settings
from backend.monitor import Monitor
from backend.scratchpad import Scratchpad


def test_agent_versions_accept_legacy_and_unknown_heartbeats_and_survive_restart(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.updates.APP_VERSION", "3.4.0")
    store = Scratchpad(tmp_path)
    store.initialize()
    registry = AgentRegistry(store.connect)
    app = FastAPI()
    app.include_router(agents_router(registry, lambda: None))
    heartbeat = {"name": "Mac", "os": "macos", "timestamp": datetime.now(timezone.utc).isoformat()}
    versions = {"legacy": None, "unknown": "nightly", "older": "3.3.9",
                "prerelease": "v3.4.0-rc.1", "equal": "3.4.0+build.1", "newer": "3.4.1"}
    with TestClient(app) as client:
        for device, version in versions.items():
            payload = heartbeat if version is None else {**heartbeat, "agent_version": version}
            assert client.post(f"/api/agents/{device}/heartbeat", json=payload).json() == {"commands": []}
        assert client.post("/api/agents/too-long/heartbeat", json={
            **heartbeat, "agent_version": "x" * 33,
        }).status_code == 422
        response = client.get("/api/agents").json()
    assert response["hub_version"] == "3.4.0"
    assert {row["device_id"]: row["agent_version"] for row in response["devices"]} == versions
    assert {row["device_id"] for row in response["devices"] if row["agent_outdated"]} == {"older", "prerelease"}

    registry.flush_profiles()
    restored = AgentRegistry(store.connect)
    restored.restore_profiles()
    assert {row["device_id"]: row["agent_version"] for row in restored.list()} == versions


def test_mac_hub_uses_most_active_visible_client_and_local_http_lease():
    with patch("backend.monitor.MacSystemSampler"), patch("backend.monitor.monotonic", return_value=100) as clock:
        monitor = Monitor(Settings(), {"platform": "macos"})
        assert monitor.detail_interval() == 30
        scratchpad = monitor.subscribe()
        deck = monitor.subscribe()
        assert monitor.detail_interval() == 15  # legacy clients that haven't sent their first state
        monitor.set_client_state(deck, visible=True, active_telemetry=True)
        assert monitor.detail_interval() == 3
        monitor.set_client_state(deck, visible=True, active_telemetry=False)
        assert monitor.detail_interval() == 15
        monitor.set_client_state(deck, visible=False, active_telemetry=True)
        assert monitor.detail_interval() == 15
        monitor.unsubscribe(scratchpad)
        assert monitor.detail_interval() == 30
        monitor.note_local_request()
        assert monitor.detail_interval() == 15
        clock.return_value += 8
        assert monitor.detail_interval() == 30


def test_remote_view_headers_lease_expires_without_release_and_legacy_clients_keep_coverage():
    registry = AgentRegistry()
    app = FastAPI()
    app.include_router(agents_router(registry, lambda: None))
    hb = {"os": "macos", "name": "Mac", "timestamp": datetime.now(timezone.utc).isoformat()}
    with TestClient(app) as client, patch("backend.agents.monotonic", return_value=100) as clock:
        def beat(name, adaptive=True):
            response = client.post(f"/api/agents/{name}/heartbeat", json=hb,
                                   headers={"X-Vitals-Adaptive": "1"} if adaptive else {})
            assert response.json() == {"commands": []}
            return response.headers.get("X-Vitals-Sample-Detail")

        def view(target):
            response = client.get("/api/agents", headers={"X-Vitals-Viewed-Device": target} if target else {})
            return {row["device_id"]: row["online"] for row in response.json()["devices"]}

        assert beat("first") == beat("second") == "idle"
        view("first")
        clock.return_value += 2.5
        view("first")
        view("hub")  # another tab must not cancel a valid device lease
        clock.return_value += 7.9
        assert beat("first") == "live" and beat("second") == "idle"
        clock.return_value += 0.1
        assert beat("first") == "idle"
        view(None)
        assert beat("first") == beat("second") == "live"
        assert beat("second", False) is None
        clock.return_value += 16
        assert not view("hub")["second"]


def test_remote_view_wakes_existing_idle_stream_and_deadline_matches_negotiated_interval():
    async def scenario():
        registry = AgentRegistry()
        hb = Heartbeat(os="macos", name="test", timestamp=datetime.now(timezone.utc))
        headers = {}
        with patch("backend.agents.monotonic", return_value=20) as clock:
            registry.heartbeat("mac", hb, cadence_headers=headers)
            assert headers["X-Vitals-Sample-Interval"] == "3"  # command fallback without SSE
            stream = registry.stream("mac")
            try:
                assert await anext(stream) == b": connected\n\n"
                registry.heartbeat("mac", hb, cadence_headers=headers)
                assert headers["X-Vitals-Sample-Interval"] == "25"
                clock.return_value += 24
                assert registry.list()[0]["online"]
                waiting = asyncio.create_task(anext(stream))
                await asyncio.sleep(0)
                await asyncio.to_thread(registry.list, viewed_target="mac")
                assert await asyncio.wait_for(waiting, timeout=1) == b": viewer\n\n"
                registry.heartbeat("mac", hb, cadence_headers=headers)
                assert headers["X-Vitals-Sample-Interval"] == "3"
                clock.return_value += 9
                registry.heartbeat("mac", hb, cadence_headers=headers)
                clock.return_value += 38
                assert not registry.list()[0]["online"]
            finally:
                await stream.aclose()

    asyncio.run(scenario())
