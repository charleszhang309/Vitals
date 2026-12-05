import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import median
from threading import Lock
from time import perf_counter
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest

from backend.alert_context import alert_context
from backend.backup import Backups
from backend.backup_database import copy_portable_database
from backend.config import FinanceConfig, HealthConfig, Settings
from backend.dated_rate_history import DatedRateHistory
from backend.expenses import ExpenseStore, ReceiptInput, SubscriptionInput, SubscriptionPatch
from backend.focus_timer import LegacyTimer, TimerAction
from backend.health import HealthStore
from backend.life import LifeStore
from backend.monitor import AlertEvent, Rules
from backend.rates import Rates
from backend.scratchpad import Scratchpad
from backend import scratchpad_receipts as receipts


def test_forecast_5000_subscriptions(tmp_path):
    store = Scratchpad(tmp_path)
    ledger = ExpenseStore(store.connect, ZoneInfo("UTC"), Rates(FinanceConfig()))
    ledger.initialize()
    with store.connect() as db:
        db.executemany("""INSERT INTO subscriptions(name,amount_minor,currency,cycle,billing_anchor,active)
            VALUES (?,?,'CAD','month',?,1)""",
            ((f"Subscription {i}", 100 + i, f"2025-01-{1 + i % 30:02}") for i in range(5000)))
    times = []
    for _ in range(7):
        start = perf_counter()
        result = ledger.forecast(date(2026, 1, 1))
        times.append((perf_counter() - start) * 1000)
    assert result["total"] == "129975.00"
    assert len(result["items"]) == 30 and result["next_cursor"]["after_id"] == 871
    print(f"5000 monthly subscriptions, median first page {median(times):.2f} ms")


@pytest.mark.parametrize("state", ["running", "paused", "expired"])
def test_portable_round_trip(tmp_path, state):
    store = Scratchpad(tmp_path / "source")
    store.initialize()
    zone = ZoneInfo("America/Toronto")
    life = LifeStore(store.connect, zone)
    life.initialize()
    now = datetime.now(timezone.utc)
    session = uuid4()
    life.timer.transact(LegacyTimer(revision=0, started_at=now, deadline=now + timedelta(minutes=10),
        session_id=session, duration_s=600, label="Planning"), "hub")
    if state == "paused":
        life.timer.transact(TimerAction(action="pause", revision=1), "hub")
    elif state == "expired":
        with store.connect() as db:
            db.execute("UPDATE focus_timer SET started_at=?, deadline=?",
                       ((now - timedelta(minutes=10)).isoformat(), now.timestamp() - 1))
    quotes = DatedRateHistory(None, store.connect)
    quotes.initialize()
    quotes.store(7200, [dict(status="live", base="CAD", target="USD", rate=2, date="2026-11-27")])
    note = store.add_text("Portable note")
    opened = receipts.send(store, note["id"], "hub", "mac")
    receipts.attach(store, [note.copy()], "mac")
    receipts.open_item(store, note["id"], "mac", [opened["id"]])
    pending = receipts.send(store, note["id"], "", "hub")
    removed = receipts.send(store, note["id"], "mac", "viewer")
    receipts.cancel(store, removed["id"], "mac")
    health = HealthStore(store.connect, HealthConfig(timezone=zone.key))
    health.initialize()
    with store.connect() as db:
        for stamp in ("2026-11-25T23:58:00+00:00", "2026-11-26T00:01:00+00:00"):
            db.execute("INSERT INTO health_samples VALUES('step_count',?,'{\"qty\":3}',1,?)", (stamp, stamp))
        db.execute("""INSERT INTO alert_history(kind,title,message,target,device_id,created_at)
                      VALUES('disk_space','Disk','C: 剩余 3 GiB','C:','hub',?)""", (now.isoformat(timespec="milliseconds"),))
    saved = Backups(store, store.database.parent, Lock()).export()
    target = Scratchpad(tmp_path / "destination")
    backup = Backups(target, target.database.parent, Lock(), zone.key)
    try:
        with Path(saved.path).open("rb") as stream:
            preview = backup.stage(stream, inspect=True)
        assert not preview["legacy_format"] and preview["counts"]["health_days"] == 1
        backup.finish_preview(UUID(preview["stage_id"]), restore=True)
    finally:
        saved.directory.cleanup()
    with backup.restore_on_startup():
        restored_health = HealthStore(target.connect, HealthConfig(timezone=zone.key))
        assert restored_health.summary(datetime.fromisoformat(stamp))["totals"]["step_count"] == 6
        timer = LifeStore(target.connect, zone).timer
        row, status, _ = timer.transact(None, None)
        assert status == 200 and row["state"] == ("idle" if state == "expired" else state)
        if state != "expired":
            assert row["session_id"] == str(session) and row["label"] == "Planning"
            assert row["revision"] == (2 if state == "paused" else 1)
        timer.transact(None, None)
        with target.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM focus_sessions WHERE id=?", (str(session),)).fetchone()[0] == (state == "expired")
            assert db.execute("SELECT session_id FROM focus_timer_imports").fetchone()[0] == str(session)
            assert tuple(db.execute("SELECT rate,rate_date FROM rate_snapshots").fetchone()) == (2, "2026-11-27")
            assert db.execute("SELECT opened_at FROM scratchpad_deliveries WHERE id=?", (opened["id"],)).fetchone()[0]
            assert db.execute("SELECT delivered_at FROM scratchpad_deliveries WHERE id=?", (pending["id"],)).fetchone()[0] is None
            db.execute("""INSERT INTO alert_history(kind,title,message,target,device_id,created_at)
                SELECT kind,title,'C: 剩余 9 GiB',target,device_id,created_at FROM alert_history WHERE id=1""")
        assert receipts.send(target, note["id"], "mac", "viewer")["id"] > removed["id"]
        context = alert_context(target, 1, Settings(), lambda _: pytest.fail("read destination telemetry"))
        assert not context["live_allowed"] and [p["value"] for p in context["points"]] == [3]
        assert [p["value"] for p in alert_context(target, 2, Settings())["points"]] == [9]


def test_legacy_portable_state_defaults(tmp_path):
    store = Scratchpad(tmp_path / "legacy")
    store.initialize()
    LifeStore(store.connect, ZoneInfo("UTC")).initialize()
    with store.connect() as db:
        for table in ("focus_timer", "focus_timer_imports", "scratchpad_deliveries"):
            db.execute(f"DROP TABLE {table}")
        db.execute("CREATE TABLE rate_snapshots(base,target,hour,rate)")
        db.execute("INSERT INTO rate_snapshots VALUES('CAD','USD',7200,2)")
    restored = Scratchpad(tmp_path / "restored")
    copy_portable_database(store.database, restored.database.parent)
    with restored.connect() as db:
        assert tuple(db.execute("SELECT state,revision FROM focus_timer").fetchone()) == ("idle", 0)
        assert not db.execute("SELECT * FROM scratchpad_deliveries").fetchall()
        assert db.execute("SELECT rate_date FROM rate_snapshots").fetchone()[0] is None


@pytest.mark.parametrize("invalid", ["timer", "receipt", "import", "date"])
def test_invalid_portable_state_rejected(tmp_path, invalid):
    store = Scratchpad(tmp_path / "source")
    store.initialize()
    LifeStore(store.connect, ZoneInfo("UTC")).initialize()
    DatedRateHistory(None, store.connect).initialize()
    with store.connect() as db:
        db.execute({
            "timer": "UPDATE focus_timer SET state='running'",
            "receipt": "INSERT INTO scratchpad_deliveries(item_id,sender,target,created_at) VALUES(123,'','hub','broken')",
            "import": "INSERT INTO focus_timer_imports VALUES('invalid session')",
            "date": "INSERT INTO rate_snapshots VALUES('CAD','USD',7200,2,'Friday')",
        }[invalid])
    with pytest.raises(ValueError):
        copy_portable_database(store.database, tmp_path / "restored")


def test_forecast_summary_revision_and_bounded_preview(tmp_path):
    store = Scratchpad(tmp_path)
    rates = Rates(FinanceConfig())
    ledger = ExpenseStore(store.connect, ZoneInfo("UTC"), rates)
    ledger.initialize()

    def summary():
        return asyncio.run(ledger.summary(None, preview=True))

    for i in range(4):
        bill = ledger.add_subscription(SubscriptionInput(name=str(i), amount=1, currency="CAD",
            cycle="month", next_billing_date=ledger.local_date()))
    initial = summary()
    assert len(initial["upcoming_bills"]) == 2
    assert len(asyncio.run(ledger.summary(None))["upcoming_bills"]) == 4
    assert initial == summary()
    ledger.update_subscription(bill["id"], SubscriptionPatch(amount=2))
    edited = summary()
    assert edited["upcoming_bills"] == initial["upcoming_bills"]
    assert edited["forecast_revision"] != initial["forecast_revision"]
    changes = [edited["forecast_revision"]]
    ledger.set_budget(Decimal(100))
    changes.append(summary()["forecast_revision"])
    payload = ReceiptInput(amount=3, merchant="Test", currency="CAD")
    ledger.add_receipt(payload, source="apple_pay", ingest_key="one")
    changes.append(summary()["forecast_revision"])
    ledger.add_receipt(payload, source="apple_pay", ingest_key="one")
    assert summary()["forecast_revision"] == changes[-1]
    ledger.delete_subscription(bill["id"])
    changes.append(summary()["forecast_revision"])
    history = DatedRateHistory(rates, store.connect)
    history.initialize()
    history.store(7200, [dict(status="live", base="CAD", target="USD", rate=2, date="2026-11-27")])
    changes.append(summary()["forecast_revision"])
    quote = dict(status="live", base="CAD", target="USD", rate=2, date="2026-11-27")
    history.store(10800, [quote])
    assert summary()["forecast_revision"] == changes[-1]
    history.store(14400, [{**quote, "date": "2026-11-28"}])
    changes.append(summary()["forecast_revision"])
    store.initialize()
    Backups(store, tmp_path, Lock()).maintenance(idle=False)
    changes.append(summary()["forecast_revision"])
    assert len(set(changes)) == len(changes)


def test_quote_revision_changes_only_when_forecast_rate_or_date_changes():
    rates = Rates(FinanceConfig())
    quote = dict(base="CAD", quote="USD", rate=0.75, date="2026-12-01")

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[quote]))) as client:
            original = rates.forecast_revision
            await rates.fetch(client, "CAD", ["USD"])
            priced = rates.forecast_revision
            assert priced != original
            await rates.fetch(client, "CAD", ["USD"])
            assert rates.forecast_revision == priced
            quote["date"] = "2026-12-02"
            await rates.fetch(client, "CAD", ["USD"])
            assert rates.forecast_revision != priced

    asyncio.run(exercise())


def test_comma_mountpoint_for_new_and_legacy_alerts(tmp_path):
    store = Scratchpad(tmp_path)
    store.initialize()
    stamp = "2026-12-04T12:00:00.000+00:00"
    rules = Rules(Settings())
    alerts = []
    disk = "/Volumes/Work, Archive"
    other = "/Volumes/Backup"
    rules.add_alert(alerts, "disk_space", "Disk", {disk: disk + " 剩余 1 GiB", other: other + " 剩余 7 GiB"}, stamp, 0)
    store.record_alerts(alerts, "hub")
    with store.connect() as db:
        assert db.execute("SELECT readings FROM alert_history").fetchone()[0]
        db.execute("""INSERT INTO alert_history(kind,title,message,target,device_id,created_at)
                      SELECT kind,title,message,target,device_id,'2026-12-04T12:01:00.000+00:00' FROM alert_history""")
        key = db.execute("""INSERT INTO alert_history(kind,title,message,target,device_id,created_at)
            VALUES('disk_space','Disk',?,?, 'hub','2026-12-04T12:02:00.000+00:00')""", (other + " 剩余 9 GiB", other)).lastrowid
    assert alert_context(store, 2, Settings())["targets"] == sorted([disk, other])
    assert [p["value"] for p in alert_context(store, key, Settings())["points"]] == [7, 7, 9]


def test_existing_alert_database_migrates_once_and_keeps_unverified_history_separate(tmp_path):
    store = Scratchpad(tmp_path)
    stamp = "2026-12-04T12:00:00.000+00:00"
    with store.connect() as db:
        db.execute("""CREATE TABLE alert_history(id INTEGER PRIMARY KEY, kind TEXT, title TEXT, message TEXT,
                      target TEXT, device_id TEXT, created_at TEXT)""")
        db.execute("INSERT INTO alert_history VALUES(1,'disk_space','Disk','C: 剩余 2 GiB','C:','hub',?)", (stamp,))
        db.execute("CREATE INDEX alert_context_series ON alert_history(device_id,kind,target,created_at,id)")
    store.initialize()
    store.record_alerts([AlertEvent("disk_space", "Disk", "C: 剩余 8 GiB", stamp, "C:")], "hub")
    store.initialize()
    with store.connect() as db:
        plan = db.execute("""EXPLAIN QUERY PLAN SELECT id FROM alert_history
            WHERE device_id=? AND kind=? AND created_at BETWEEN ? AND ? ORDER BY created_at,id""",
            ("hub", "disk_space", stamp, stamp)).fetchone()[3]
        assert "alert_device_time" in plan and "created_at>?" in plan
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='alert_context_series'").fetchone()
    older = alert_context(store, 1, Settings(), lambda _: pytest.fail("unverified origin"))
    newer = alert_context(store, 2, Settings())
    assert not older["live_allowed"] and [p["value"] for p in older["points"]] == [2]
    assert newer["live_allowed"] and [p["value"] for p in newer["points"]] == [8]


@pytest.mark.parametrize("metric,payload,at", [
    ("step_count", "{}", "2026-12-01T12:00:00Z"),
    ("heart_rate", '{"min":60,"max":60,"avg":60,"count":0}', "2026-12-01T12:00:00Z"),
    ("sleep_segment", '{"rem":"broken"}', "2026-12-01T12:00:00Z"),
    ("sleep_analysis", '{"stages":{}}', "2026-12-01T12:00:00Z"),
    ("step_count", '{"qty":5}', "missing date"),
])
def test_staging_rejects_invalid_health_samples(tmp_path, metric, payload, at):
    from backend.tests.test_backup_portability import fixture_hub, archive_bytes
    source = fixture_hub(tmp_path / "source")
    HealthStore(source.store.connect, HealthConfig()).initialize()
    with source.store.connect() as db:
        db.execute("INSERT INTO health_samples VALUES(?,?,?,1,'2026-12-01T12:00:00Z')", (metric, at, payload))
    with pytest.raises(ValueError):
        source.stage(archive_bytes(source.store.database))
    assert not source.pending.exists()
