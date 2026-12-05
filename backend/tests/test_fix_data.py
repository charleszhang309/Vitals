import asyncio
from datetime import datetime, timezone
import json
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agents import AgentRegistry, EnrollmentRequest, Heartbeat
from backend.ai import vitals_context
from backend.ai_tools import AiTools
from backend.alerts import alerts_router
from backend.config import FinanceConfig, HealthConfig, Settings
from backend.expenses import ExpenseStore, expenses_router
from backend.health import HealthStore
from backend.host_session import host_router
from backend.tests.hostauth import host_client
from backend.life import LifeStore, life_router
from backend.monitor import AlertEvent, Monitor
from backend.rates import Rates
from backend.reminders import RemindersSync, sync_reminders
from backend.scratchpad import Scratchpad, scratchpad_router


def test_reminder_conflicts_do_not_block_unrelated_acknowledgements(tmp_path):
    store = LifeStore(Scratchpad(tmp_path).connect, ZoneInfo("UTC"))
    store.initialize()
    for title in ("Restored", "Already mapped", "Other", "Unrelated"):
        store.add_task("todos", title)
    with store.connect() as db:
        db.execute("UPDATE todos SET updated_at='2026-01-01T12:00:00.000000+00:00'")
        db.execute("UPDATE todos SET external_id='restored',external_source='apple_reminders' WHERE id=1")
        db.execute("UPDATE todos SET external_id='list-a',external_source='apple_reminders' WHERE id=2")
    ack = lambda key, remote, day: dict(local_id=key, external_id=remote, updated_at=f"2026-01-0{day}T12:00:00Z")
    reply = sync_reminders(store, RemindersSync(acknowledgements=[
        ack(1, "restored", 2), ack(2, "list-b", 1), ack(3, "other", 1), ack(4, "foreign", 2),
    ]))
    assert [item["reason"] for item in reply["conflicts"]] == ["restored_revision", "mapping_changed", "unverified_revision"]
    assert [(row["local_id"], row["action"]) for row in reply["changes"]] == [(1, "update"), (2, "update"), (4, "create")]
    assert reply["changes"][2]["external_id"] is None
    reply = sync_reminders(store, RemindersSync(acknowledgements=[ack(1, "restored", 1), ack(2, "list-a", 1), ack(4, "fresh", 1)]))
    assert reply == {"changes": [], "has_more": False}


def test_legacy_recipient_cannot_receive_until_enrolled(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    registry = AgentRegistry(store.connect)
    registry.restore_profiles()
    registry.heartbeat("legacy", Heartbeat(os="macos", name="Mac", timestamp=datetime.now(timezone.utc)))
    app = FastAPI()
    app.include_router(scratchpad_router(store, 1024, agents=registry))
    item = store.add_text("note")["id"]
    with TestClient(app) as client:
        assert client.get("/api/scratchpad/recipients").json() == []
        path = f"/api/scratchpad/{item}/deliveries"
        assert client.post(path, json={"target": "legacy"}).status_code == 404
        registry.enroll("legacy", EnrollmentRequest(kind="agent", name="Mac"))
        assert client.get("/api/scratchpad/recipients").json() == [{"device_id": "legacy", "name": "Mac"}]
        assert client.post(path, json={"target": "legacy"}).status_code == 201


def test_history_database_error_still_queues_alert():
    store = Mock()
    store.record_alerts.side_effect = sqlite3.OperationalError("disk full")
    monitor = Monitor(Settings(webhook={"kind": "json", "json_url": "https://example.test"}),
                      {"platform": "windows"}, alert_store=store)
    alert = AlertEvent("disk_space", "Disk", "C: 1 GiB", datetime.now(timezone.utc).isoformat(), "C:")
    asyncio.run(monitor.record_and_notify([alert], "hub"))
    assert monitor.notifications.get_nowait() is alert
    store.record_alerts.assert_called_once()


def test_old_file_signatures_do_not_consume_import_slots(tmp_path, monkeypatch):
    folder = tmp_path / "export"
    folder.mkdir()
    store = Scratchpad(tmp_path)
    health = HealthStore(store.connect, HealthConfig(export_dir=str(folder)))
    health.initialize()
    known_files = []
    with store.connect() as db:
        for index in range(24):
            path = folder / f"old-{index}.json"
            path.write_text("{}")
            os.utime(path, (100, 100))
            db.execute("INSERT INTO health_file_imports VALUES(?,?,2)", (str(path.resolve()), 101_000_000_000))
            known_files.append(path)
    other = folder / "latest.json"
    other.write_text(json.dumps({"type": "steps", "value": 12, "start": "2026-11-25T13:00:00Z"}))
    original_open = type(folder).open
    def opened(path, *args, **kwargs):
        assert path not in known_files
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(type(folder), "open", opened)
    health.scan()
    assert [row["file"] for row in health.import_status()["items"]] == ["latest.json"]
    assert health.summary(datetime(2026, 11, 25, 15, tzinfo=timezone.utc))["totals"]["step_count"] == 12


def test_chat_health_preserves_pending_sleep(tmp_path):
    summary = dict(date="2026-12-01", available=True, totals={}, latest={}, heart_rate={"today": None},
                   sleep={"total_minutes": 400, "start": "2026-11-29T20:00:00Z"},
                   sleep_minutes=None, sleep_status="pending_sync")
    health = SimpleNamespace(zone=ZoneInfo("UTC"), summary=lambda *_: summary, weekly_comparison=lambda: {})
    chat = asyncio.run(vitals_context(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())), health,
                                      None, SimpleNamespace(latest=None)))["health"]
    today = asyncio.run(AiTools(None, health, None, None, None, None, None, None).get_health_comparison(None, None))["today"]
    assert chat["sleep_status"] == today["sleep_status"] == "pending_sync"
    assert chat["sleep_start"] is chat["sleep_end"] is chat["sleep_minutes"] is today["sleep"] is None


def test_data_route_ids_and_unknown_alert_threshold(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    life = LifeStore(store.connect, ZoneInfo("UTC"))
    life.initialize()
    ledger = ExpenseStore(store.connect, life.zone, Rates(FinanceConfig()))
    ledger.initialize()
    app = FastAPI()
    app.include_router(host_router())
    app.include_router(alerts_router(store, Settings(), None))
    app.include_router(life_router(life, lambda: None))
    app.include_router(expenses_router(ledger))
    large = 2**63
    with TestClient(app) as api:
        for path in ("todos", "countdowns", "habits"):
            assert api.delete(f"/api/{path}/{large}").status_code == 422
        assert api.get(f"/api/alerts/{large}/context").status_code == 422
        assert api.get(f"/api/expenses/forecast?after_id={large}").status_code == 422
        assert api.get("/api/expenses/forecast?after_id=0").status_code == 200
        with store.connect() as db:
            db.execute("""INSERT INTO alert_history(kind,title,message,target,device_id,created_at)
                          VALUES('disk_space','Disk','C: 1 GiB','C:','hub','2026-12-01T10:00:00+00:00')""")
        remote = api.get("/api/alerts/1/context").json()
        assert remote["threshold"] is None and not remote["historical_threshold"]
        assert "current_threshold" not in remote
        with host_client(app) as paired:
            detail = paired.get("/api/alerts/1/context").json()
            assert detail["threshold"] is None and detail["current_threshold"] == Settings().alerts.disk_free_gib
