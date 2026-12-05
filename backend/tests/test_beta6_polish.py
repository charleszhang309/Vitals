import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from backend.alert_context import alert_context
from backend.config import FinanceConfig, Settings
from backend.dated_rate_history import DatedRateHistory
from backend.deck import Step
from backend.deck_actions import DeckActions
from backend.expenses import ExpenseStore, ReceiptInput, SubscriptionInput
from backend.rate_history import RateHistory
from backend.rates import Rates
from backend.scratchpad import Scratchpad


@pytest.fixture
def store(tmp_path):
    store = Scratchpad(tmp_path / "fixture")
    store.initialize()
    return store


def test_preview_routes_mixed_steps_and_shares_audio_checks(monkeypatch):
    settings = Settings(launchers=[dict(id="site", name="Site", kind="url", target="https://example.org/")])
    device = {"device_id": "studio", "name": "Studio", "os": "macos", "online": True, "snapshot": {
        "volume": {"devices": [{"id": "a"}], "muted": False}, "capabilities": ["open_url"]}}
    agents = SimpleNamespace(list=lambda: [device], aliases=lambda: {})
    media = SimpleNamespace(volume=AsyncMock(return_value={"percent": 0, "devices": [{"id": "a"}, {"id": "b"}]}))
    engine = DeckActions(settings, None, "macos", agents, None, media, SimpleNamespace(catalog=lambda: []))
    steps = [Step(action={"id": key, "params": args}) for key, args in [
        ("launcher", {"id": "site"}), ("webhook", {"id": "absent"}), ("open_url", {"url": "https://example.org/"}),
        ("volume", {"step": 5}), ("audio_cycle", {}), ("mute", {}), ("text", {"text": "test"})]]
    rows = asyncio.run(engine.preview(steps, "studio"))["steps"]
    assert [row["destination"] for row in rows] == ["browser", "hub", *["device"] * 5]
    assert [row["status"] for row in rows] == [
        "available", "unconfigured", "available", "unavailable", "unavailable", "unavailable", "unavailable"]
    for step in steps[3:5]:
        with pytest.raises(HTTPException) as error:
            asyncio.run(engine.invoke(step.action, "studio", None))
        assert error.value.status_code == 409
    assert asyncio.run(engine.invoke(steps[0].action, "studio", None))["effect"] == "link"
    relative = [Step(action={"id": "desktop", "params": {"action": "lock"}}), steps[3], steps[5]]
    device["snapshot"]["volume"]["percent"] = 50
    def statuses():
        return [row["status"] for row in asyncio.run(engine.preview(relative, "studio"))["steps"]]
    assert statuses() == ["available", "unavailable", "unavailable"]
    device["snapshot"]["capabilities"].append("scene_control_v2")
    assert statuses() == ["available"] * 3
    monkeypatch.setattr("backend.deck_actions.keyboard_policy.status", lambda: {
        "keyboard_control_enabled": False, "post_event": True})
    assert asyncio.run(engine.preview(steps[3:4], "hub"))["steps"][0]["status"] == "unknown"
    asyncio.run(engine.audio(None, None))
    local = asyncio.run(engine.preview(steps[3:], "hub"))["steps"]
    assert [row["status"] for row in local] == ["available", "available", "unavailable", "unavailable"]
    media.volume.assert_awaited_once()


def test_grouped_observations_filter_values_and_battery_interval(store):
    start = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    def stamp(seconds):
        return (start + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")

    def add(db, kind, target, msg, seconds):
        return db.execute("""INSERT INTO alert_history(kind,target,message,title,device_id,created_at)
            VALUES (?,?,?,'Alert','hub',?)""", (kind, target, msg, stamp(seconds))).lastrowid

    with store.connect() as db:
        disk = add(db, "disk_space", "C:, D:", "C: 剩余 8 GiB，D: 剩余 4 GiB", 0)
        add(db, "disk_space", "C:", "C: 剩余 7 GiB", -120)
        add(db, "disk_space", "E:, D:", "E: 剩余 1 GiB，D: 剩余 5 GiB", -60)
        add(db, "disk_space", "CC:", "CC: 剩余 2 GiB", -30)
        battery = add(db, "peripheral_battery", "mouse", "Mouse 电量 20%", 0)
        add(db, "peripheral_battery", "mouse", "Mouse 电量 17%", 60)
    assert [p["value"] for p in alert_context(store, disk, Settings())["points"]] == [7, 5, 4]
    for delay, last_segment in [(120, 0), (181, 1)]:
        sample = {"peripherals": [{"id": "mouse", "battery": 12, "updated_at": stamp(delay)}]}
        points = alert_context(store, battery, Settings(), lambda _: sample)["points"]
        assert [(p["interval"], p["segment"]) for p in points] == [(60, 0), (60, 0), (60, last_segment)]


def test_forecast_partial_coverage_and_persisted_quote_dates(store, monkeypatch):
    rates = Rates(FinanceConfig())
    ledger = ExpenseStore(store.connect, ZoneInfo("UTC"), rates)
    ledger.initialize()
    ledger.local_date = lambda: date(2026, 12, 4)
    ledger.set_budget(Decimal("100"))
    history = RateHistory(rates, store.connect)
    history.initialize()
    quote = dict(base="CAD", target="USD", rate=2, date="2026-11-27", status="live")
    hour = 1_800_000_000
    history.store(hour, [quote])
    collector = DatedRateHistory(rates, store.connect)
    collector.initialize()
    ledger.add_subscription(SubscriptionInput(name="Music", amount=10, currency="USD", cycle="month",
                                               next_billing_date="2026-12-10"))
    monkeypatch.setattr(rates, "expense_quotes", AsyncMock(return_value={}))
    for code in ["JPY", "CAD"]:
        ledger.add_receipt(ReceiptInput(merchant="Cafe", amount=10, currency=code, occurred_at="2026-12-01T00:00:00Z"))
        summary = asyncio.run(ledger.summary(None))
        forecast = ledger.forecast()
        assert summary["missing_rates"] == forecast["missing_rates"] == ["JPY"]
        remaining = summary["monthly_budget"]["remaining"]
        assert forecast["month_end_remaining"] == (None if remaining is None else "85.00")
        assert forecast["items"][0]["rate_date"] is None
    collector.store(hour + 3600, [quote])
    assert ledger.forecast()["items"][0]["rate_date"] == "2026-11-27"
