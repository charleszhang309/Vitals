"""账单、Apple Pay 交易和订阅续费提醒。"""

import asyncio
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
import re
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from .config import WebhookConfig
from .monitor import Rules, send_webhook, utc_now
from .rates import Rates
from .scratchpad import ItemID


logger = logging.getLogger(__name__)
WALLET_AMOUNT = re.compile(
    r"(?:(?:[A-Z]{2})?[$€£¥￥₹₩]\s*|[A-Z]{3}\s+)?"
    r"(?P<number>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+)"
    r"(?:\s+[A-Z]{3})?"
)
ZERO_DECIMALS = {"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF",
                 "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF"}
THREE_DECIMALS = {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}
FOUR_DECIMALS = {"CLF", "UYW"}
RECEIPT_COLUMNS = "id, amount_minor, currency, merchant, category, card, note, source, occurred_at"
# An anchor on the 29th–31st renews on the last available day of a shorter month.
FORECAST_RENEWALS = """
    WITH RECURSIVE days(due) AS (
        SELECT :today UNION ALL SELECT date(due, '+1 day') FROM days WHERE due < :last_day
    )
    SELECT due, s.id, s.name, s.currency, s.amount_minor
    FROM days CROSS JOIN subscriptions s INDEXED BY forecast_billing_day
    WHERE s.active=1 AND s.billing_anchor <= due
      AND substr(s.billing_anchor,9,2) BETWEEN substr(due,9,2) AND
          CASE WHEN substr(date(due,'+1 day'),9,2)='01' THEN '31' ELSE substr(due,9,2) END
      AND (s.cycle='month' OR substr(s.billing_anchor,6,2)=substr(due,6,2))
"""
NAME = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
SHORT_TEXT = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
NOTE = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]
CURRENCY = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{3}$")]
INGEST_KEY = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
CYCLE = Literal["month", "year"]


def parse_amount(value):
    if isinstance(value, str):
        match = WALLET_AMOUNT.fullmatch(value.strip().upper()) if len(value) <= 64 else None
        if not match:
            raise ValueError("金额格式无效")
        return match["number"].replace(",", "")
    return value


AMOUNT = Annotated[Decimal, BeforeValidator(parse_amount), Field(gt=0, le=999_999_999_999)]


class BudgetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: AMOUNT | None
    currency: CURRENCY | None = None


class BaseCurrencyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_currency: CURRENCY


class PaymentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: AMOUNT
    currency: CURRENCY | None = None


class ReceiptInput(PaymentInput):
    merchant: NAME
    category: SHORT_TEXT = ""
    card: SHORT_TEXT = ""
    note: NOTE = ""
    occurred_at: AwareDatetime | None = None


class ApplePayInput(ReceiptInput):
    transaction_id: INGEST_KEY | None = None


class SubscriptionInput(PaymentInput):
    name: NAME
    cycle: CYCLE
    next_billing_date: date
    active: bool = True


class PaymentPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: AMOUNT | None = None
    currency: CURRENCY | None = None
    expected: dict[str, str | bool | None] = Field(default_factory=dict)

    def checked_fields(self, current):
        if any(key not in current or current[key] != value for key, value in self.expected.items()):
            raise HTTPException(409, "记录已更改，请重新打开编辑器。")
        return self.model_dump(exclude_unset=True, exclude={"expected"})


class ReceiptPatch(PaymentPatch):
    merchant: NAME | None = None
    category: SHORT_TEXT | None = None
    card: SHORT_TEXT | None = None
    note: NOTE | None = None
    occurred_at: AwareDatetime | None = None


class SubscriptionPatch(PaymentPatch):
    name: NAME | None = None
    cycle: CYCLE | None = None
    next_billing_date: date | None = None
    active: bool | None = None


def precision(currency):
    if currency in ZERO_DECIMALS:
        return 0
    if currency in THREE_DECIMALS:
        return 3
    if currency in FOUR_DECIMALS:
        return 4
    return 2


def amount_from_minor(amount_minor, currency):
    return Decimal(amount_minor).scaleb(-precision(currency))


def amount_text(amount_minor, currency):
    return format(amount_from_minor(amount_minor, currency), "f")


def covered_spending(base, totals, quotes):
    total = Decimal(0)
    missing = []
    for currency, minor in totals.items():
        rate = 1 if currency == base else quotes.get(currency, {}).get("rate")
        if rate is None:
            missing.append(currency)
        else:
            total += amount_from_minor(minor, currency) / Decimal(str(rate))
    converted = None if totals and len(totals) == len(missing) else total.quantize(
        Decimal(1).scaleb(-precision(base)), rounding=ROUND_HALF_UP)
    return converted, sorted(missing)


def stamp(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def next_billing_date(anchor: date, cycle: CYCLE, today: date) -> date | None:
    if anchor >= today:
        return anchor
    start = anchor.year * 12 + anchor.month - 1
    current = today.year * 12 + today.month - 1
    interval = 12 if cycle == "year" else 1
    month_index = start + (current - start) // interval * interval
    for index in (month_index, month_index + interval):
        year, month = divmod(index, 12)
        if year > date.max.year:
            return None
        month += 1
        candidate = date(year, month, min(anchor.day, monthrange(year, month)[1]))
        if candidate >= today:
            return candidate
    return None


def public_payment(row):
    item = dict(row)
    item["amount"] = amount_text(item.pop("amount_minor"), item["currency"])
    return item


def public_subscription(row, today):
    result = public_payment(row)
    due = next_billing_date(date.fromisoformat(result.pop("billing_anchor")), result["cycle"], today)
    result["next_billing_date"] = due.isoformat() if due else None
    result["active"] = bool(result["active"])
    return result


def sort_subscriptions(items):
    return sorted(items, key=lambda item: (not item["active"], item["next_billing_date"] or "9999-12-31", item["id"]))


class ExpenseStore:
    def __init__(self, connect, zone: ZoneInfo, rates: Rates):
        self.connect = connect
        self.zone = zone
        self.rates = rates
        self.bark_lock = asyncio.Lock()
        self.upcoming_preview = None

    def initialize(self):
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS expenses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
                    currency TEXT NOT NULL,
                    merchant TEXT NOT NULL,
                    category TEXT NOT NULL,
                    card TEXT NOT NULL,
                    note TEXT NOT NULL,
                    source TEXT NOT NULL CHECK(source IN ('manual', 'apple_pay')),
                    occurred_at TEXT NOT NULL,
                    ingest_key TEXT UNIQUE
                );
                CREATE INDEX IF NOT EXISTS expenses_date ON expenses(occurred_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS expense_budgets (
                    currency TEXT PRIMARY KEY NOT NULL,
                    amount_minor INTEGER NOT NULL CHECK(amount_minor > 0)
                );
                CREATE TABLE IF NOT EXISTS expense_settings (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    base_currency TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
                    currency TEXT NOT NULL,
                    cycle TEXT NOT NULL CHECK(cycle IN ('month', 'year')),
                    billing_anchor TEXT NOT NULL,
                    active INTEGER NOT NULL CHECK(active IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS subscription_reminders (
                    subscription_id INTEGER NOT NULL,
                    due_date TEXT NOT NULL,
                    PRIMARY KEY(subscription_id, due_date)
                );
                CREATE INDEX IF NOT EXISTS forecast_billing_day ON subscriptions
                    (substr(billing_anchor,9,2),billing_anchor) WHERE active=1;
                CREATE TABLE IF NOT EXISTS expense_revision (
                    id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL
                );
                INSERT OR IGNORE INTO expense_revision VALUES (1, lower(hex(randomblob(16))));
            """)

    @staticmethod
    def changed(db):
        db.execute("UPDATE expense_revision SET token=lower(hex(randomblob(16))) WHERE id=1")

    def local_date(self, now=None):
        return (now or datetime.now(timezone.utc)).astimezone(self.zone).date()

    def _base_currency(self, db):
        row = db.execute("SELECT base_currency FROM expense_settings WHERE id=1").fetchone()
        return row["base_currency"] if row else self.rates.base

    def base_currency(self):
        with self.connect() as db:
            return self._base_currency(db)

    def set_base_currency(self, currency):
        with self.connect() as db:
            db.execute("""INSERT INTO expense_settings(id,base_currency) VALUES (1,?)
                ON CONFLICT(id) DO UPDATE SET base_currency=excluded.base_currency""", (currency,))
            self.changed(db)
        return {"base_currency": currency}

    def money(self, amount, currency):
        currency = currency or self.base_currency()
        if amount is None:
            raise HTTPException(422, "请输入金额")
        digits = precision(currency)
        numerator, denominator = amount.as_integer_ratio()
        minor, remainder = divmod(numerator * 10**digits, denominator)
        if remainder:
            raise HTTPException(422, f"{currency} 金额最多支持 {digits} 位小数")
        return minor, currency

    def month_receipts(self, today):
        start = today.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
        bounds = tuple(stamp(datetime.combine(day, time.min, self.zone)) for day in (start, end))
        with self.connect() as db:
            return db.execute(f"""SELECT {RECEIPT_COLUMNS} FROM expenses
                WHERE occurred_at >= ? AND occurred_at < ? ORDER BY occurred_at DESC, id DESC""", bounds).fetchall()

    def receipt(self, db, item_id):
        row = db.execute(f"SELECT {RECEIPT_COLUMNS} FROM expenses WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "找不到这笔账单")
        return public_payment(row)

    def list_receipts(self):
        today = self.local_date()
        return {"date": today.isoformat(), "time_zone": self.zone.key, "base_currency": self.base_currency(),
                "currencies": self.rates.currencies, "items": [public_payment(row) for row in self.month_receipts(today)]}

    def budget(self):
        with self.connect() as db:
            return self._budget(db, self._base_currency(db))

    def _budget(self, db, currency):
        row = db.execute("SELECT amount_minor FROM expense_budgets WHERE currency=?", (currency,)).fetchone()
        return {"currency": currency, "amount": amount_text(row["amount_minor"], currency) if row else None}

    def set_budget(self, amount, expected_currency=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            currency = self._base_currency(db)
            if expected_currency is not None and expected_currency != currency:
                raise HTTPException(409, "预算币种已更改，请重新打开编辑器。")
            if amount is None:
                db.execute("DELETE FROM expense_budgets WHERE currency=?", (currency,))
            else:
                minor, _ = self.money(amount, currency)
                db.execute("""INSERT INTO expense_budgets(currency,amount_minor) VALUES (?,?)
                    ON CONFLICT(currency) DO UPDATE SET amount_minor=excluded.amount_minor""", (currency, minor))
            self.changed(db)
        return {"currency": currency, "amount": None if amount is None else amount_text(minor, currency)}

    def get_receipt(self, item_id):
        with self.connect() as db:
            return self.receipt(db, item_id)

    def add_receipt(self, payload, *, source="manual", ingest_key=None):
        amount_minor, currency = self.money(payload.amount, payload.currency)
        occurred_at = stamp(payload.occurred_at or datetime.now(timezone.utc))
        with self.connect() as db:
            cursor = db.execute("""INSERT INTO expenses(amount_minor,currency,merchant,category,card,note,source,occurred_at,ingest_key)
                VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(ingest_key) DO NOTHING""",
                                (amount_minor, currency, payload.merchant, payload.category, payload.card, payload.note,
                                 source, occurred_at, ingest_key))
            item_id = cursor.lastrowid if cursor.rowcount else db.execute(
                "SELECT id FROM expenses WHERE ingest_key=?", (ingest_key,)).fetchone()["id"]
            if cursor.rowcount:
                self.changed(db)
            return self.receipt(db, item_id)

    def update_receipt(self, item_id, update):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            fields = self.receipt(db, item_id)
            patch = update.checked_fields(fields)
            fields["amount"] = Decimal(fields["amount"])
            fields.update(patch)
            if any(fields[key] is None for key in ("merchant", "category", "card", "note")):
                raise HTTPException(422, "请填写有效的账单资料")
            amount_minor, currency = self.money(fields["amount"], fields["currency"])
            occurred_at = fields["occurred_at"]
            if not isinstance(occurred_at, str):
                occurred_at = stamp(occurred_at or datetime.now(timezone.utc))
            db.execute("""UPDATE expenses SET amount_minor=?,currency=?,merchant=?,category=?,card=?,note=?,occurred_at=?
                WHERE id=?""", (amount_minor, currency, fields["merchant"], fields["category"],
                                fields["card"], fields["note"], occurred_at, item_id))
            self.changed(db)
            return self.receipt(db, item_id)

    def delete_receipt(self, item_id):
        with self.connect() as db:
            if not db.execute("DELETE FROM expenses WHERE id=?", (item_id,)).rowcount:
                raise HTTPException(404, "找不到这笔账单")
            self.changed(db)

    def subscriptions(self, today):
        with self.connect() as db:
            rows = db.execute("""SELECT subscriptions.*, MAX(subscription_reminders.due_date) AS reminded_date
                FROM subscriptions LEFT JOIN subscription_reminders ON subscriptions.id=subscription_reminders.subscription_id
                GROUP BY subscriptions.id""")
            return sort_subscriptions(public_subscription(row, today) for row in rows)

    def subscription_row(self, db, item_id):
        row = db.execute("""SELECT *, (SELECT MAX(due_date) FROM subscription_reminders WHERE subscription_id=?) AS reminded_date
                FROM subscriptions WHERE id=?""", (item_id, item_id)).fetchone()
        if row is None:
            raise HTTPException(404, "找不到这项订阅")
        return row

    def get_subscription(self, item_id):
        with self.connect() as db:
            return public_subscription(self.subscription_row(db, item_id), self.local_date())

    def add_subscription(self, payload):
        amount_minor, currency = self.money(payload.amount, payload.currency)
        with self.connect() as db:
            cursor = db.execute("""INSERT INTO subscriptions(name,amount_minor,currency,cycle,billing_anchor,active)
                VALUES (?,?,?,?,?,?)""", (payload.name, amount_minor, currency, payload.cycle,
                                          payload.next_billing_date.isoformat(), payload.active))
            self.changed(db)
            return public_subscription(self.subscription_row(db, cursor.lastrowid), self.local_date())

    def update_subscription(self, item_id, update):
        today = self.local_date()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.subscription_row(db, item_id)
            current = public_subscription(row, today)
            fields = {**current, "amount": Decimal(current["amount"]), **update.checked_fields(current)}
            if any(fields[key] is None for key in ("name", "cycle", "active")) or (
                "next_billing_date" in update.model_fields_set and update.next_billing_date is None
            ):
                raise HTTPException(422, "请填写有效的订阅资料")
            amount_minor, currency = self.money(fields["amount"], fields["currency"])
            due = fields["next_billing_date"]
            if isinstance(due, date):
                due = due.isoformat()
            anchor = row["billing_anchor"]
            if due is not None and (due != current["next_billing_date"] or fields["cycle"] != current["cycle"]):
                anchor = due
            db.execute("""UPDATE subscriptions SET name=?,amount_minor=?,currency=?,cycle=?,billing_anchor=?,active=?
                WHERE id=?""", (fields["name"], amount_minor, currency, fields["cycle"], anchor, fields["active"], item_id))
            self.changed(db)
            return public_subscription(self.subscription_row(db, item_id), today)

    def delete_subscription(self, item_id):
        with self.connect() as db:
            if not db.execute("DELETE FROM subscriptions WHERE id=?", (item_id,)).rowcount:
                raise HTTPException(404, "找不到这项订阅")
            db.execute("DELETE FROM subscription_reminders WHERE subscription_id=?", (item_id,))
            self.changed(db)

    def snapshot(self, today, preview=False):
        with self.connect() as db:
            db.execute("BEGIN")
            revision = db.execute("SELECT token FROM expense_revision WHERE id=1").fetchone()[0]
            if preview:
                key = today, revision
                cached = self.upcoming_preview
                if cached is None or cached[0] != key:
                    def due(anchor, cycle):
                        result = next_billing_date(date.fromisoformat(anchor), cycle, today)
                        return result.isoformat() if result else None

                    db.create_function("next_due", 2, due, deterministic=True)
                    rows = db.execute("""SELECT id, next_due(billing_anchor,cycle) AS due FROM subscriptions
                        WHERE active=1 AND due IS NOT NULL ORDER BY due,id LIMIT 2""")
                    upcoming = [public_subscription(self.subscription_row(db, row["id"]), today) for row in rows]
                    self.upcoming_preview = key, upcoming
                else:
                    upcoming = cached[1]
        if not preview:
            upcoming = [item for item in self.subscriptions(today) if item["active"] and item["next_billing_date"]]
        receipts = self.month_receipts(today)
        totals = defaultdict(int)
        for row in receipts:
            totals[row["currency"]] += row["amount_minor"]
        return receipts, totals, upcoming, self.budget(), revision

    def forecast(self, today=None, *, after_date=None, after_id=0, limit=30):
        today = today or self.local_date()
        end = today + timedelta(days=30)
        month_end = today.replace(day=monthrange(today.year, today.month)[1])
        with self.connect() as db:
            db.execute("BEGIN")
            base = self._base_currency(db)
            budget = self._budget(db, base)["amount"]
            rates = self.rates.cache.copy()
            historical_quotes = {}
            snapshot_columns = {r["name"] for r in db.execute("PRAGMA table_info(rate_snapshots)")}
            unit = Decimal(1).scaleb(-precision(base))

            def estimate(minor, currency):
                amount = amount_from_minor(minor, currency)
                if currency == base:
                    return amount, None
                key = (base, currency)
                quote = rates.get(key, {})
                if snapshot_columns and key not in historical_quotes and not quote.get("rate"):
                    date_column = "rate_date" if "rate_date" in snapshot_columns else "NULL"
                    row = db.execute(f"""SELECT rate,{date_column} AS rate_date FROM rate_snapshots WHERE base=? AND target=?
                        ORDER BY hour DESC LIMIT 1""", key).fetchone()
                    historical_quotes[key] = {"rate": row["rate"], "date": row["rate_date"]} if row else {}
                quote = historical_quotes.get(key, quote)
                if not quote.get("rate"):
                    return None, None
                value = amount / Decimal(str(quote["rate"]))
                return value.quantize(unit, rounding=ROUND_HALF_UP), quote.get("date")

            # Sum individually rounded estimates exactly, with constant aggregate state.
            missing_renewals = set()

            class ForecastSum:
                def __init__(self):
                    self.total = Decimal(0)

                def step(self, minor, currency):
                    value, _ = estimate(minor, currency)
                    if value is None:
                        missing_renewals.add(currency)
                        self.total = None
                    elif self.total is not None:
                        self.total += value

                def finalize(self):
                    return format(self.total, "f") if self.total is not None else None

            db.create_aggregate("forecast_sum", 2, ForecastSum)
            params = {"today": today.isoformat(), "end": end.isoformat(), "month_end": month_end.isoformat(),
                      "has_budget": budget is not None, "after_date": after_date.isoformat() if after_date else "",
                      "after_id": after_id, "page_size": limit + 1}
            last_day = end - timedelta(days=1)
            params["last_day"] = (max(last_day, month_end) if budget is not None else last_day).isoformat()
            count, total, month_count, monthly = db.execute(f"""
                SELECT count(*) FILTER (WHERE due < :end),
                       forecast_sum(amount_minor,currency) FILTER (WHERE due < :end),
                       count(*) FILTER (WHERE :has_budget AND due <= :month_end),
                       forecast_sum(amount_minor,currency) FILTER (WHERE :has_budget AND due <= :month_end)
                FROM ({FORECAST_RENEWALS})""", params).fetchone()
            remaining = None
            missing = []
            if budget is not None:
                start_month = datetime.combine(today.replace(day=1), time.min, self.zone)
                next_month = datetime.combine(month_end + timedelta(days=1), time.min, self.zone)
                spent = db.execute("""SELECT currency,SUM(amount_minor) FROM expenses
                    WHERE occurred_at >= ? AND occurred_at < ? GROUP BY currency""", (stamp(start_month), stamp(next_month)))
                # Summary prices recorded receipts from the expense quote cache only.
                totals = dict(spent)
                recorded, missing = covered_spending(base, totals, {
                    code: rates.get((base, code), {}) for code in totals})
                if recorded is not None and (not month_count or monthly is not None):
                    remaining = Decimal(budget) - recorded - Decimal(monthly or 0)

            page = db.execute(f"""SELECT * FROM ({FORECAST_RENEWALS}) WHERE due < :end
                AND (due,id) > (:after_date,:after_id) ORDER BY due,id LIMIT :page_size""", params).fetchall()
            items = []
            for bill in page[:limit]:
                minor, currency = bill["amount_minor"], bill["currency"]
                value, rate_date = estimate(minor, currency)
                items.append({"id": bill["id"], "date": bill["due"], "name": bill["name"],
                              "currency": currency, "amount": amount_text(minor, currency),
                              "estimate": format(value, "f") if value is not None else None, "rate_date": rate_date})
        cursor = {"after_date": items[-1]["date"], "after_id": items[-1]["id"]} if len(page) > limit else None
        return {"base_currency": base, "items": items, "next_cursor": cursor,
                "total": total if count else "0", "has_budget": budget is not None,
                "missing_rates": sorted(set(missing) | missing_renewals),
                "month_end_remaining": format(remaining, "f") if remaining is not None else None}

    async def summary(self, client, *, preview=False):
        today = self.local_date()
        receipts, totals, upcoming, settings, revision = await run_in_threadpool(self.snapshot, today, preview)
        base, budget_amount = settings["currency"], settings["amount"]
        targets = set(totals) - {base}
        quotes = await self.rates.expense_quotes(client, base, targets) if targets else {}
        converted, missing = covered_spending(base, totals, quotes)
        budget = None
        if budget_amount is not None:
            limit = Decimal(budget_amount)
            budget = {"amount": budget_amount, "remaining": None, "used_percent": None}
            if converted is not None:
                budget["remaining"] = format(limit - converted, "f")
                budget["used_percent"] = int(converted * 1000 / limit) / 10
        return {"date": today.isoformat(), "time_zone": self.zone.key, "base_currency": base,
                "forecast_revision": f"{today}:{revision}:{self.rates.forecast_revision}",
                "month_total": format(converted, "f") if converted is not None else None, "monthly_budget": budget,
                "monthly_count": len(receipts), "missing_rates": missing,
                "totals_by_currency": {code: amount_text(minor, code) for code, minor in sorted(totals.items())},
                "recent_expenses": [public_payment(row) for row in receipts[:4]], "upcoming_bills": upcoming}

    def due_reminders(self, today):
        deadline = (today + timedelta(days=3)).isoformat()
        items = self.subscriptions(today)
        with self.connect() as db:
            reminded = {tuple(row) for row in db.execute("""SELECT subscription_id,due_date FROM subscription_reminders
                WHERE due_date BETWEEN ? AND ?""", (today.isoformat(), deadline))}
        return [item for item in items if item["active"] and item["next_billing_date"]
                and item["next_billing_date"] <= deadline and (item["id"], item["next_billing_date"]) not in reminded]

    def record_reminder(self, item_id, due):
        with self.connect() as db:
            cursor = db.execute("""INSERT OR IGNORE INTO subscription_reminders(subscription_id,due_date)
                SELECT id, ? FROM subscriptions WHERE id=?""", (due, item_id))
            if cursor.rowcount:
                self.changed(db)

    async def bark_if_due(self, client, webhook: WebhookConfig, now=None):
        if webhook.kind != "bark":
            return
        async with self.bark_lock:
            today = self.local_date(now)
            for item in await run_in_threadpool(self.due_reminders, today):
                due = item["next_billing_date"]
                message = f"{item['name']} 将于 {due} 续费，金额 {item['amount']} {item['currency']}。"
                event = Rules.event("subscription_due", "订阅续费提醒", message, utc_now())
                try:
                    await asyncio.wait_for(send_webhook(client, webhook, event), webhook.timeout_seconds)
                except Exception as error:
                    logger.warning("订阅续费提醒发送失败（%s）", type(error).__name__)
                else:
                    await run_in_threadpool(self.record_reminder, item["id"], due)

    async def run_bark(self, client, webhook: WebhookConfig):
        while True:
            try:
                await self.bark_if_due(client, webhook)
            except Exception as error:
                logger.warning("无法检查订阅续费提醒（%s）", type(error).__name__)
            await asyncio.sleep(300)


def expenses_router(store: ExpenseStore):
    router = APIRouter(prefix="/api", tags=["expenses"])

    @router.get("/expenses")
    def list_receipts(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return store.list_receipts()

    @router.get("/expenses/forecast")
    def forecast(response: Response, after_date: date | None = None, after_id: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
                 limit: Annotated[int, Query(ge=1, le=100)] = 30):
        response.headers["Cache-Control"] = "no-store"
        return store.forecast(after_date=after_date, after_id=after_id, limit=limit)

    @router.get("/expenses/summary")
    async def summary(request: Request, response: Response, preview: bool = False):
        response.headers["Cache-Control"] = "no-store"
        return await store.summary(request.app.state.external_client, preview=preview)

    @router.get("/expenses/budget")
    def budget(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return store.budget()

    @router.put("/expenses/budget")
    def set_budget(payload: BudgetInput):
        return store.set_budget(payload.amount, payload.currency)

    @router.put("/expenses/base-currency")
    def set_base_currency(payload: BaseCurrencyInput):
        return store.set_base_currency(payload.base_currency)

    @router.post("/expenses", status_code=201)
    def create_receipt(payload: ReceiptInput):
        return store.add_receipt(payload)

    @router.post("/expenses/ingest", status_code=201)
    def ingest(payload: ApplePayInput, idempotency_key: Annotated[INGEST_KEY | None, Header()] = None):
        if idempotency_key and payload.transaction_id and idempotency_key != payload.transaction_id:
            raise HTTPException(422, "交易 ID 与幂等键不一致")
        return store.add_receipt(payload, source="apple_pay", ingest_key=idempotency_key or payload.transaction_id)

    @router.get("/expenses/{item_id}")
    def get_receipt(item_id: ItemID, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return store.get_receipt(item_id)

    @router.put("/expenses/{item_id}")
    @router.patch("/expenses/{item_id}")
    def update_receipt(item_id: ItemID, update: ReceiptPatch):
        return store.update_receipt(item_id, update)

    @router.delete("/expenses/{item_id}", status_code=204)
    def delete_receipt(item_id: ItemID):
        store.delete_receipt(item_id)

    @router.get("/subscriptions")
    def list_subscriptions(response: Response):
        response.headers["Cache-Control"] = "no-store"
        today = store.local_date()
        return {"date": today.isoformat(), "base_currency": store.base_currency(),
                "currencies": store.rates.currencies, "items": store.subscriptions(today)}

    @router.post("/subscriptions", status_code=201)
    def create_subscription(payload: SubscriptionInput):
        return store.add_subscription(payload)

    @router.get("/subscriptions/{item_id}")
    def get_subscription(item_id: ItemID, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return store.get_subscription(item_id)

    @router.put("/subscriptions/{item_id}")
    @router.patch("/subscriptions/{item_id}")
    def update_subscription(item_id: ItemID, update: SubscriptionPatch):
        return store.update_subscription(item_id, update)

    @router.delete("/subscriptions/{item_id}", status_code=204)
    def delete_subscription(item_id: ItemID):
        store.delete_subscription(item_id)

    return router
