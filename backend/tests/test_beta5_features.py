from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from threading import Lock
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.agents import AgentRegistry, EnrollmentRequest, Heartbeat
from backend.alerts import alerts_router
from backend.backup import Backups, backup_router
from backend.config import FinanceConfig, Settings
from backend.deck import DeckStore, deck_router
from backend.deck_actions import DeckActions
from backend.expenses import ExpenseStore, expenses_router
from backend.life import FocusInput, LifeStore
from backend.monitor import AlertEvent
from backend.rates import Rates
from backend.scratchpad import Scratchpad, scratchpad_router


@pytest.fixture
def store(tmp_path):
    scratch = Scratchpad(tmp_path / "fixture")
    scratch.initialize()
    return scratch


def client(router):
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_preview_resolves_saved_steps_and_redacts_parameters(store):
    deck = DeckStore(store.connect)
    deck.initialize()
    settings = Settings(deck={"webhooks": [{"id": "notify", "name": "Hook", "url": "https://example.org/private/token?key=secret"}]})
    engine = DeckActions(settings, None, "linux", AgentRegistry(), None, None, SimpleNamespace(catalog=lambda: []))
    api = client(deck_router(deck, engine))
    steps = [{"action": {"id": "webhook", "params": {"id": "notify", "body": '{"key":"secret"}'}}, "delay_ms": 450},
             {"action": {"id": "open_folder", "params": {"folder": "custom:missing"}}}]
    layout = {"scenes": [{"id": "scene", "title": "Test", "tiles": [{"kind": "action", "steps": steps}]}]}
    api.put("/api/deck", json={"layout": layout, "revision": 0}).raise_for_status()
    path = "/api/deck/preview?target=hub&revision=1&scene=scene&slot=0"
    response = api.get(path)
    response.raise_for_status()
    first, second = response.json()["steps"]
    assert (first["detail"], first["delay_ms"], second["status"]) == ("example.org", 450, "unconfigured")
    assert "checked_at" in response.json() and "secret" not in response.text and "/private" not in response.text
    assert api.get(path.replace("revision=1", "revision=0")).status_code == 409
    assert all(s["status"] == "unavailable" for s in api.get(path.replace("hub", "missing")).json()["steps"])


def test_alert_window_target_gaps_history_limit_and_threshold(store):
    at = datetime.now(timezone.utc).replace(microsecond=0)
    def record(offset, target="gpu"):
        event = AlertEvent("gpu_temperature", "GPU", "gpu 94.0 °C", (at + timedelta(seconds=offset)).isoformat(timespec="milliseconds"), target)
        event.threshold, event.interval = 91, 1
        return event
    store.record_alerts([record(0), record(-1801), record(601), record(2, "other"), *[record(s) for s in range(-510, -200)]], "hub")
    result = client(alerts_router(store, Settings(), None)).get("/api/alerts/1/context").json()
    assert result["threshold"] == 91 and result["historical_threshold"]
    assert len(result["points"]) == 240
    assert result["points"][0]["segment"] == 0 and result["points"][-1]["segment"] == 1
    assert all(p["value"] == 94 and -1800 <= (datetime.fromisoformat(p["at"]) - at).total_seconds() <= 600 for p in result["points"])


def test_gap_focus_label_survives_retries_and_edit(store):
    service = LifeStore(store.connect, ZoneInfo("UTC"))
    service.initialize()
    entry = FocusInput(session_id=uuid4(), duration_minutes=25, label="Before review")
    service.record_focus(entry)
    service.record_focus(entry)
    service.change_focus(entry.session_id, 20)
    assert [(e["label"], e["duration_minutes"]) for e in service.focus()["items"]] == [("Before review", 20)]


def test_forecast_uses_cache_preserves_anchor_and_excludes_projections_from_receipts(store, monkeypatch):
    rates = Rates(FinanceConfig())
    rates.cache["CAD", "USD"] = {"rate": .8, "date": "2026-02-25"}
    ledger = ExpenseStore(store.connect, ZoneInfo("UTC"), rates)
    ledger.initialize()
    monkeypatch.setattr(ledger, "local_date", lambda now=None: date(2026, 2, 1))
    api = client(expenses_router(ledger))
    api.put("/api/expenses/budget", json={"amount": "100"}).raise_for_status()
    for anchor, amount, currency in [("2026-01-31", "8", "USD"), ("2026-02-01", "2", "CAD")]:
        api.post("/api/subscriptions", json={"name": anchor, "cycle": "month", "next_billing_date": anchor,
                                             "amount": amount, "currency": currency}).raise_for_status()
    result = api.get("/api/expenses/forecast").json()
    assert [i["date"] for i in result["items"]] == ["2026-02-01", "2026-02-28", "2026-03-01"]
    assert result["items"][1]["rate_date"] == "2026-02-25" and result["total"] == "14.00"
    assert result["month_end_remaining"] == "88.00" and api.get("/api/expenses").json()["items"] == []
    rates.cache.clear()
    assert api.get("/api/expenses/forecast").json()["total"] is None


def test_receipts_require_target_fetch_open_is_idempotent_and_sender_can_cancel(store):
    registry = AgentRegistry(store.connect)
    registry.heartbeat("mac", Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc)))
    changes = []
    api = client(scratchpad_router(store, 10000, agents=registry, identify=lambda r: r.headers.get("X-Vitals-Device-Id"),
                                   on_change=lambda: changes.append(True)))
    item = store.add_text("note")["id"]
    path = f"/api/scratchpad/{item}/deliveries"
    sender, target = ({"X-Vitals-Device-Id": d} for d in ("hub", "mac"))
    assert api.post(path, json={"target": "mac"}, headers=sender).status_code == 404
    registry.enroll("mac", EnrollmentRequest(kind="agent", name="Mac"))
    receipt = api.post(path, json={"target": "mac"}, headers=sender).raise_for_status().json()
    assert receipt["delivered_at"] is None
    assert "incoming" not in api.get("/api/scratchpad", headers={"X-Vitals-Viewed-Device": "mac"}).json()[0]
    assert api.get("/api/scratchpad", headers=target).json()[0]["incoming"][0]["delivered_at"]
    for _ in range(2):
        assert api.post(path + "/open", json={"ids": [receipt["id"]]}, headers=target).status_code == 204
    assert len(changes) == 3
    status = api.get("/api/scratchpad", headers=sender).json()[0]["sent"][0]
    assert status["opened_at"] and api.delete(f"/api/scratchpad/deliveries/{receipt['id']}", headers=sender).status_code == 409
    next_id = api.post(path, json={"target": "mac"}, headers=sender).json()["id"]
    assert next_id != receipt["id"]
    assert api.delete(f"/api/scratchpad/deliveries/{next_id}", headers=sender).status_code == 204
    api.post(path, json={"target": "mac"}, headers=sender)
    with store.connect() as db:
        db.execute("UPDATE scratchpad_deliveries SET created_at='2000-01-01'")
    assert api.get("/api/scratchpad", headers=sender).json()[0]["sent"][0]["expired"]
    store.delete(item)
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM scratchpad_deliveries").fetchone()


def test_backup_inspect_cancel_and_commit_once(store):
    service = LifeStore(store.connect, ZoneInfo("UTC"))
    service.initialize()
    store.add_text("one")
    store.add_file(BytesIO(b"abc"), "item.txt", 3, "text/plain")
    backups = Backups(store, store.database.parent, Lock())
    api = client(backup_router(backups))
    archive = api.get("/api/system/backup").content
    path = "/api/system/backup"
    def inspect():
        reply = api.post(path + "/inspect", content=archive, headers={"Content-Type": "application/zip"})
        reply.raise_for_status()
        return reply.json()
    result = inspect()
    assert result["created_at"] and result["version"] and not result["newer"] and not result["partial"]
    assert result["counts"]["scratchpad"] == 2 and result["counts"]["file_bytes"] == 3 and not backups.pending.exists()
    assert api.delete(path + "/inspect/" + result["stage_id"]).status_code == 204
    assert not list(backups.work.glob("preview-*"))
    expired = UUID(inspect()["stage_id"])
    backups.finish_preview(expired, expiry=True)
    assert api.post(path + "/restore/" + str(expired)).status_code == 404
    token = inspect()["stage_id"]
    assert api.post(path + "/restore/" + token).status_code == 202 and backups.pending.exists()
    assert api.post(path + "/restore/" + token).status_code == 404
