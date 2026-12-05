import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.agents import AgentRegistry, agents_router
from backend.ai import AiState, DailyBriefing
from backend.alerts import alerts_router
from backend.config import GIB, Settings, load_settings
from backend.inventory_models import Peripheral
from backend.monitor import AlertEvent, Monitor, Rules, utc_now
from backend.native_inventory import NativeInventory
from backend.scratchpad import Scratchpad


def peripheral(level, *, charging=False, connected=True):
    return Peripheral(id="mouse", name="Mouse", kind="mouse", source="bluetooth", parts=None,
                      battery=level, charging=charging, connected=connected, updated_at=utc_now())


def sample(stamp):
    return {
        "timestamp": stamp, "cpu": {"usage_percent": 0},
        "gpus": [{"id": "gpu0", "usage_percent": 0, "temperature_c": 100}],
        "disks": [{"mountpoint": "D:/", "free_bytes": GIB}],
    }


@pytest.fixture
def store(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    return store


def test_peripheral_hysteresis_and_cooldown_are_per_device():
    rules = Rules(Settings(alerts={"cooldown_seconds": 60}))

    def tick(now, level, *, charging=False, device="hub"):
        return rules.evaluate_peripherals(device, [peripheral(level, charging=charging)], "stamp", now)

    assert tick(0, 20, charging=True) == []
    assert tick(1, 20)[0]["message"] == "Mouse 电量 20%"
    assert tick(2, 20, device="mac-test")[0]["type"] == "peripheral_battery"
    assert tick(65, 24) == []
    assert tick(66, 19) == []  # Still latched even after cooldown expired.
    assert tick(67, 25) == []
    assert len(tick(68, 20)) == 1
    assert tick(70, 18, charging=True) == []
    assert tick(71, 18) == []
    assert tick(127, 18) == []
    assert len(tick(128, 18)) == 1


def test_sleeping_peripheral_neither_alerts_nor_clears_the_latch():
    rules = Rules(Settings(alerts={"cooldown_seconds": 60}))

    def tick(now, level, *, asleep=False, charging=False):
        row = peripheral(level, charging=charging).model_copy(update={"asleep": asleep})
        return rules.evaluate_peripherals("hub", [row], "stamp", now)

    assert tick(1, 10, asleep=True) == []
    assert len(tick(2, 10)) == 1
    assert tick(63, 90, asleep=True, charging=True) == []
    assert tick(64, 10) == []
    assert tick(65, 90, charging=True) == []
    assert len(tick(66, 10)) == 1


def test_monitor_records_all_alert_kinds_and_prunes_with_scratchpad_retention_off(store):
    settings = Settings(alerts={"temperature_seconds": 0}, webhook={"kind": "json", "json_url": "https://example.com"})
    monitor = Monitor(settings, {"platform": "windows"}, alert_store=store)
    now = datetime.now(timezone.utc)
    stamp = now.isoformat(timespec="milliseconds")
    events = monitor.rules.evaluate(sample(stamp), {"CPU": 100}, 0)
    completed = Rules.event("task_completed", "Task", "Done", stamp)

    async def emit():
        await monitor.record_and_notify([*events, completed], "hub")
        await monitor.on_peripherals("mac-test", [peripheral(15)])
        assert [monitor.notifications.get_nowait()["type"] for _ in range(5)] == [
            "cpu_temperature", "gpu_temperature", "disk_space", "task_completed", "peripheral_battery",
        ]
        assert monitor.notifications.empty()

    asyncio.run(emit())
    items = store.alert_history(7, 20)
    assert {item["kind"]: (item["target"], item["device_id"]) for item in items} == {
        "cpu_temperature": ("CPU", "hub"), "gpu_temperature": ("gpu0", "hub"),
        "disk_space": ("D:/", "hub"), "peripheral_battery": ("mouse", "mac-test"),
    }

    def old_alert(age, message):
        return AlertEvent("disk_space", "Disk", message, (now - age).isoformat(timespec="milliseconds"), "D:/")

    store.record_alerts([old_alert(timedelta(days=30, seconds=1), "expired"),
                         old_alert(timedelta(days=30), "boundary")], "hub")
    assert store.retention_days() is None
    store.cleanup(now)
    with store.connect() as db:
        messages = {row["message"] for row in db.execute("SELECT message FROM alert_history")}
    assert "expired" not in messages
    assert "boundary" in messages


def test_alert_settings_patch_validates_and_updates_live_rules(store, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "alerts": {"disk_free_gib": 0, "enabled": {"gpu_temperature": False}},
        "webhook": {"kind": "bark", "bark_url_template": "https://example.com/private/{title}/{body}"},
    }), encoding="utf-8")
    settings = load_settings(path)
    app = FastAPI()
    app.state.monitor = Monitor(settings, {"platform": "windows"}, alert_store=store)
    app.include_router(alerts_router(store, settings, path))
    endpoint = "/api/alerts/settings"
    with TestClient(app) as client:
        original = client.get(endpoint).json()
        assert original == {
            "cpu_temperature_c": 90, "gpu_temperature_c": 90, "temperature_seconds": 30, "disk_free_gib": 0,
            "peripheral_battery_percent": 20, "cooldown_seconds": 1800, "push_configured": True,
            "enabled": {"cpu_temperature": True, "gpu_temperature": False, "disk_space": True, "peripheral_battery": True},
        }
        for invalid in (
            {"cpu_temperature_c": 39}, {"gpu_temperature_c": 111}, {"temperature_seconds": 3601},
            {"disk_free_gib": 0}, {"peripheral_battery_percent": 51}, {"cooldown_seconds": 59},
            {"enabled": {"disk_space": "true"}}, {"enabled": {"unknown": False}}, {"cooldown_seconds": None},
            {"push_configured": False},
        ):
            assert client.patch(endpoint, json=invalid).status_code == 422

        update = {
            "cpu_temperature_c": 80, "temperature_seconds": 0, "disk_free_gib": 2, "cooldown_seconds": 60,
            "peripheral_battery_percent": 25, "enabled": {"disk_space": False},
        }
        expected = {**original, **update, "enabled": {**original["enabled"], **update["enabled"]}}
        rules = app.state.monitor.rules
        assert rules.evaluate(sample(utc_now()), {"CPU": 85}, 0) == []
        response = client.patch(endpoint, json=update)
        assert response.status_code == 200
        assert response.json() == client.get(endpoint).json() == expected
        assert [event["type"] for event in rules.evaluate(sample(utc_now()), {"CPU": 85}, 1)] == ["cpu_temperature"]
        assert rules.evaluate_peripherals("hub", [peripheral(24)], utc_now(), 1)
        assert load_settings(path).alerts.model_dump() == {key: value for key, value in expected.items()
                                                          if key != "push_configured"}


def test_history_api_and_peripherals_without_push(store, tmp_path):
    settings = Settings()
    monitor = Monitor(settings, {"platform": "windows"}, alert_store=store)
    registry = AgentRegistry()
    inventory = NativeInventory("fixture", registry, on_peripherals=monitor.on_peripherals)
    inventory.native = SimpleNamespace(peripherals=lambda: [peripheral(14), peripheral(5, connected=False)])
    asyncio.run(inventory.peripherals("hub"))

    app = FastAPI()
    app.include_router(agents_router(registry, lambda: None, monitor.on_peripherals))
    app.include_router(alerts_router(store, settings, tmp_path / "settings.json"))
    with TestClient(app) as client:
        payload = {"name": "Mac", "os": "macos", "timestamp": utc_now(),
                   "peripherals": [peripheral(12).model_dump(mode="json", exclude={"asleep"})]}
        heartbeat = client.post("/api/agents/mac-test/heartbeat", json=payload)
        assert heartbeat.status_code == 200
        assert heartbeat.json() == {"commands": []}
        assert not client.get("/api/alerts/settings").json()["push_configured"]
        assert monitor.notifications.empty()

        items = client.get("/api/alerts").json()["items"]
        assert [(item["device_id"], item["message"]) for item in items] == [
            ("mac-test", "Mouse 电量 12%"), ("hub", "Mouse 电量 14%"),
        ]
        assert set(items[0]) == {"id", "kind", "title", "message", "target", "device_id", "created_at"}
        assert client.get("/api/alerts?days=1&limit=1").json() == {"items": items[:1]}
        for query in ("days=0", "days=31", "limit=0", "limit=501"):
            assert client.get(f"/api/alerts?{query}").status_code == 422
        cleared = client.delete("/api/alerts")
        assert cleared.status_code == 204 and not cleared.content
        assert client.get("/api/alerts").json() == {"items": []}


def test_daily_briefing_alert_context_keeps_health_fingerprint(store, monkeypatch):
    health = SimpleNamespace(
        revision=0, zone=timezone.utc, summary=lambda _: {"totals": {"steps": 200}, "heart_rate": {"today": None},
                                              "sleep_minutes": 420, "sleep_status": "recorded",
                                              "last_health_sync": None, "no_data_today": False},
    )
    briefing = DailyBriefing(store, health, None)
    state = AiState(Settings(ai={"enabled": True, "api_key": "fixture-key", "model": "o3"}).ai, None)
    requested = datetime.now(timezone.utc) + timedelta(minutes=2)
    day = requested.date().isoformat()
    calls = []

    async def complete(_client, _config, system, prompt, *_args, **_kwargs):
        calls.append((system, json.loads(prompt)))
        return "Briefing"

    monkeypatch.setattr("backend.ai.complete_text", complete)

    async def scenario():
        await briefing.get(None, state, now=requested)
        baseline = briefing.cached(day)["health_fingerprint"]
        for hours_ago, message in ((25, "old"), (2, "previous"), (1, "latest")):
            stamp = (requested - timedelta(hours=hours_ago)).isoformat(timespec="milliseconds")
            store.record_alerts([AlertEvent("disk_space", "Disk", message, stamp, "D:/")], "hub")
        await briefing.get(None, state, now=requested)
        assert len(calls) == 1
        await briefing.get(None, state, now=requested, refresh=True)
        assert briefing.cached(day)["health_fingerprint"] == baseline
        assert json.loads(baseline) == {"version": 1, "no_data_today": False,
                                        "sleep_minutes": 420, "heart_rate_today": None, "steps": 200}

    asyncio.run(scenario())
    assert "alerts_last_24h" not in calls[0][1]
    assert calls[1][1]["alerts_last_24h"] == [{"kind": "disk_space", "count": 2, "latest_message": "latest"}]
    assert "短分句" in calls[1][0]
