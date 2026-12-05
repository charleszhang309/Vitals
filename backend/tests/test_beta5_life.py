from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import shutil
import sqlite3
import subprocess
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.alert_context import alert_context
from backend.config import FinanceConfig, Settings
from backend.expenses import ExpenseStore, expenses_router
from backend.rates import Rates
from backend.scratchpad import Scratchpad


@pytest.fixture
def store(tmp_path):
    scratch = Scratchpad(tmp_path)
    scratch.initialize()
    return scratch


def test_alert_context_index_exists_after_init_and_request_issues_no_ddl(store, monkeypatch):
    with store.connect() as db:
        columns = [row["name"] for row in db.execute("PRAGMA index_info(alert_device_time)")]
        assert columns == ["device_id", "kind", "created_at", "id", "origin", "target", "sample_interval"]
        alert_id = db.execute("""INSERT INTO alert_history(kind,title,message,target,device_id,created_at)
            VALUES ('disk_space','Disk','5 GiB','C','hub','2026-12-04T12:00:00.000+00:00')""").lastrowid

    connect = store.connect
    statements = []

    @contextmanager
    def traced_connect():
        with connect() as db:
            db.set_trace_callback(statements.append)
            yield db

    monkeypatch.setattr(store, "connect", traced_connect)
    points = alert_context(store, alert_id, Settings())["points"]
    assert [point["value"] for point in points] == [5]
    assert not [sql for sql in statements if sql.lstrip().upper().startswith(("CREATE", "ALTER", "DROP"))]


def test_dense_context_fetches_only_sampled_messages_and_preserves_gap_edges(store, monkeypatch):
    import backend.alert_context as context_module
    from unittest.mock import Mock
    decode = Mock(wraps=context_module.target_readings)
    monkeypatch.setattr(context_module, "target_readings", decode)
    at = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)

    def stamp(ms):
        return (at + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds")

    with store.connect() as db:
        db.executemany("""INSERT INTO alert_history(kind,title,message,target,device_id,created_at,sample_interval)
            VALUES ('gpu_temperature','GPU','gpu 94 °C，aux 90 °C','gpu, aux','hub',?,0.001)""",
                       ((stamp(ms),) for ms in range(-3000, 2001) if not 100 <= ms < 150))
        alert_id = db.execute("SELECT id FROM alert_history WHERE created_at=?", (stamp(0),)).fetchone()[0]

    connect = store.connect
    bodies = 0

    @contextmanager
    def observed():
        nonlocal bodies
        with connect() as db:
            def row_factory(cursor, values):
                nonlocal bodies
                if any(column[0] == "message" for column in cursor.description):
                    bodies += 1
                    assert bodies <= 240
                return sqlite3.Row(cursor, values)

            db.row_factory = row_factory
            yield db

    monkeypatch.setattr(store, "connect", observed)
    live = {"timestamp": stamp(160), "sampling_interval_seconds": 0.001,
            "gpus": [{"id": "gpu", "temperature_c": 97}]}
    points = alert_context(store, alert_id, Settings(), lambda _: live)["points"]
    assert len(points) == 240 and bodies == 239
    assert decode.call_count == 4951 + 239 + 1  # One membership pass, selected readings, alert itself.
    by_time = {p["at"]: p for p in points}
    assert by_time[stamp(99)]["segment"] == 0 and by_time[stamp(150)]["segment"] == 1
    assert by_time[stamp(0)]["value"] == 94 and by_time[stamp(160)]["value"] == 97
    assert [points[0]["at"], points[-1]["at"]] == [stamp(-3000), stamp(2000)]


def test_forecast_pages_share_exact_totals_and_skip_receipts_without_budget(store):
    read_receipts = []

    @contextmanager
    def observed():
        with store.connect() as db:
            def observe_read(action, table, column, database, trigger):
                if action == sqlite3.SQLITE_READ and table == "expenses":
                    read_receipts.append(column)
                return sqlite3.SQLITE_OK

            db.set_authorizer(observe_read)
            yield db

    rates = Rates(FinanceConfig())
    rates.cache["CAD", "USD"] = {"rate": 2, "date": "2026-01-01"}
    ledger = ExpenseStore(observed, ZoneInfo("UTC"), rates)
    ledger.initialize()
    ledger.local_date = lambda: date(2026, 1, 1)
    with store.connect() as db:
        db.executemany("""INSERT INTO subscriptions(name,amount_minor,currency,cycle,billing_anchor,active)
            VALUES ('Same day',1,'USD','year','2025-01-03',1)""", [()] * 65)
        db.executemany("""INSERT INTO subscriptions(name,amount_minor,currency,cycle,billing_anchor,active)
            VALUES ('Boundary',250,?,?,?,?)""",
                       [('CAD', 'month', '2025-01-31', 1), ('XXX', 'year', '2020-02-02', 1),
                        ('XXX', 'month', '2027-01-03', 1), ('XXX', 'month', '2025-01-03', 0)])
        db.execute("""INSERT INTO expenses(amount_minor,currency,merchant,category,card,note,source,occurred_at)
            VALUES (100,'CAD','Test','','','','manual','2026-01-02T12:00:00+00:00')""")
    read_receipts.clear()
    app = FastAPI()
    app.include_router(expenses_router(ledger))
    api = TestClient(app)
    cursor = {}
    ids = []
    for size in (30, 30, 5):
        response = api.get("/api/expenses/forecast", params=cursor)
        response.raise_for_status()
        page = response.json()
        assert len(page["items"]) == size and page["total"] == "0.65"
        assert page["month_end_remaining"] is None
        ids.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
    assert ids == list(range(1, 66)) and cursor is None and not read_receipts
    assert api.get("/api/expenses/forecast?limit=101").status_code == 422
    ledger.set_budget(Decimal("10"))
    page = api.get("/api/expenses/forecast?limit=1").json()
    assert page["total"] == "0.65" and page["month_end_remaining"] == "5.85"
    assert read_receipts


def test_annual_leap_day_renewal_clamps_only_in_february(store):
    ledger = ExpenseStore(store.connect, ZoneInfo("UTC"), Rates(FinanceConfig()))
    ledger.initialize()
    with store.connect() as db:
        db.execute("""INSERT INTO subscriptions(name,amount_minor,currency,cycle,billing_anchor,active)
            VALUES ('Annual',100,'CAD','year','2024-02-29',1)""")
    for today, due in [(date(2025, 2, 1), "2025-02-28"), (date(2028, 2, 1), "2028-02-29")]:
        page = ledger.forecast(today)
        assert [item["date"] for item in page["items"]] == [due]
    assert ledger.forecast(date(2025, 3, 1))["items"] == []


# Exercise the actual JSX with the frontend's installed dependencies, without a browser.
FOCUS_UI_TEST = r"""
const assert = require('node:assert/strict');
const { createElement } = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const load = require('jiti').createJiti(process.cwd() + '/package.json', {
  jsx: { runtime: 'automatic' }, fsCache: false, tryNative: false, extensions: ['.js', '.jsx', '.mjs', '.cjs'],
});
const { calendarGap } = load('./src/FocusControls.jsx');
const { ClockDialog } = load('./src/Clock.jsx');
const { timelineSegments } = load('./src/AlertContext.jsx');
load('./src/i18n/messages.js').setLocale('en-US');
const now = Date.parse('2026-12-04T12:00:00Z');
const source = (id, age) => ({ id, updated_at: new Date(now - age).toISOString() });
const personal = source('personal', 0);
const agenda = { timezone: 'UTC', events: [{ source_id: 'personal', title: 'Planning',
  start: new Date(now + 30 * 60000).toISOString() }] };
function gap(other) { return calendarGap({ ...agenda, sources: [personal, other] }, now); }
assert.equal(gap(source('work', 1800000)).minutes, 25);
assert.equal(gap(source('work', 1800001)), null);
assert.equal(gap({ id: 'work', updated_at: null }), null);
for (const [state, status] of [['paused', 'Focus paused'], ['finishing', 'Saving focus session']]) {
  const focus = { [state]: true, label: 'Before planning', remaining: 120000 };
  const html = renderToStaticMarkup(createElement(ClockDialog, { focus }));
  assert.ok(html.includes(status) && html.includes(focus.label), html);
}
const iso = offset => new Date(now + offset).toISOString();
const points = [0, 1].map(segment => ({ at: iso(segment * 500), interval: 2, value: 94, segment }));
assert.equal(timelineSegments({ start: iso(0), end: iso(600), device: 'hub', target: 'gpu', points }, []).length, 2);
"""


def test_focus_calendar_freshness_and_labeled_clock_states():
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    if not shutil.which("node") or not (frontend / "node_modules/jiti").is_dir():
        pytest.skip("Requires the installed frontend dependencies")
    subprocess.run(["node", "-e", FOCUS_UI_TEST], cwd=frontend, check=True)
