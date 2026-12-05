"""Copy portable Vitals rows into a database built with the application's schema."""

from contextlib import closing
from datetime import date, datetime, timezone
import json
from math import isfinite
import re
import sqlite3
from time import monotonic
from uuid import UUID, uuid4

from fastapi import HTTPException

from .agents import AgentRegistry, DEVICE_PATTERN
from .ai_usage import UsageLedger
from .calendar_schema import initialize_create_targets
from .config import FinanceConfig, HealthConfig
from .deck import DeckStore, Layout, MAX_LAYOUT_BYTES, MAX_PROFILES, next_deck_revision, seed_deck_profiles
from .deck_plugin_manager import initialize_plugin_tables
from .expenses import ExpenseStore
from .health import HealthStore, SLEEP_PHASES
from .life import LifeStore
from .dated_rate_history import DatedRateHistory
from .rates import RatePins
from .scratchpad import Scratchpad, STORAGE_KEY


# Adding a column to an application table must never implicitly make it portable.
PORTABLE_COLUMNS = {
    "scratchpad": "id kind text filename size_bytes mime_type storage_key created_at pinned",
    "scratchpad_deliveries": "id item_id sender target created_at delivered_at opened_at expired",
    "alert_history": "id kind title message target device_id created_at threshold sample_interval readings origin",
    "scratchpad_settings": "id retention_days",
    "ai_messages": "id role content created_at",
    "ai_briefings": "date content created_at bark_attempted_at health_fingerprint",
    "ai_token_usage": "recorded_at kind tokens",
    "media_lyrics": "cache_key payload expires_at",
    "agent_profiles": "device_id alias snapshot last_seen",
    "todos": "id title day done external_source external_id updated_at deleted reminders_synced_at",
    "habits": "id title",
    "habit_logs": "habit_id day",
    "countdowns": "id title target_date note created_at",
    "focus_sessions": "id duration_minutes completed_at day started_at label",
    "focus_timer": "id state started_at duration_s remaining_s label revision updated_by session_id deadline",
    "focus_timer_imports": "session_id",
    "health_samples": "metric at payload priority updated_at",
    "health_file_imports": "path modified_ns size",
    "health_sync": "id received_at",
    "expenses": "id amount_minor currency merchant category card note source occurred_at ingest_key",
    "expense_budgets": "currency amount_minor",
    "expense_settings": "id base_currency",
    "subscriptions": "id name amount_minor currency cycle billing_anchor active",
    "subscription_reminders": "subscription_id due_date",
    "rate_pins": "id pairs",
    "rate_snapshots": "base target hour rate rate_date",
    "deck_layout": "id revision document",
    "deck_profiles": "device_id document",
    "calendar_create_targets": "source operation child",
}
REQUIRED_COLUMNS = {
    "scratchpad": set("id kind text filename size_bytes mime_type storage_key created_at".split()),
    "todos": {"id", "title", "day", "done"},
    "habits": {"id", "title"},
}
AUTOINCREMENT_TABLES = {"scratchpad", "scratchpad_deliveries", "ai_messages", "todos", "habits", "countdowns", "expenses", "subscriptions"}
LOCAL_SETTING_COLUMNS = {
    "deck_plugin_settings": "id,enabled,settings",
    "deck_plugin_management": "id,key",
    "health_export_targets": "configured_path,real_path",
}


def upload_manifest(db):
    files = {}
    for kind, key, size in db.execute("SELECT kind,storage_key,size_bytes FROM incoming.scratchpad NOT INDEXED"):
        if kind == "text" and key is None:
            continue
        if (kind != "file" or not isinstance(key, str) or not STORAGE_KEY.fullmatch(key)
                or type(size) is not int or size < 0 or key in files):
            raise ValueError("中转站记录或文件索引无效")
        files[key] = size
    return files


def validate_portable_state(db):
    invalid = "SQLite 文件缺少 Vitals 字段"

    def timestamp(value):
        if not isinstance(value, str):
            raise ValueError(invalid)
        result = datetime.fromisoformat(value)
        if result.tzinfo is None:
            raise ValueError(invalid)
        return result

    def health_time(value):
        result = timestamp(value)
        # Sleep lookback and local-day conversion need headroom at both ends.
        if result.year in (1, 9999):
            raise ValueError(invalid)
        return result

    def session_id(value):
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError(invalid)

    def number(value):
        return type(value) in (int, float) and 0 <= value <= 1e16 and isfinite(value)

    for metric, at, raw, updated in db.execute("SELECT metric,at,payload,updated_at FROM health_samples"):
        measured_at = health_time(at)
        health_time(updated)
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError(invalid)
        if metric == "sleep_segment":
            if not payload or any(key not in (*SLEEP_PHASES, "in_bed") or health_time(end) <= measured_at
                                  for key, end in payload.items()):
                raise ValueError(invalid)
        elif metric == "sleep_analysis":
            for key in ("start", "end", "in_bed_start", "in_bed_end"):
                if key not in payload:
                    raise ValueError(invalid)
                if payload[key] is not None:
                    health_time(payload[key])
            stages = payload.get("stages")
            if not isinstance(stages, dict) or type(payload.get("adjusted")) is not bool:
                raise ValueError(invalid)
            if any(key not in payload for key in ("total_minutes", "in_bed_minutes")) or any(
                value is not None and not number(value)
                for value in (payload["total_minutes"], payload["in_bed_minutes"], *stages.values())
            ):
                raise ValueError(invalid)
        elif metric == "heart_rate":
            if not all(number(payload.get(key)) for key in ("avg", "min", "max", "count")) or not payload["count"]:
                raise ValueError(invalid)
        elif not number(payload.get("qty")):
            raise ValueError(invalid)
    for (received,) in db.execute("SELECT received_at FROM health_sync"):
        health_time(received)

    for (session,) in db.execute("SELECT session_id FROM focus_timer_imports"):
        session_id(session)
    for (day,) in db.execute("SELECT DISTINCT rate_date FROM rate_snapshots WHERE rate_date IS NOT NULL"):
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
            raise ValueError(invalid)
    for row in db.execute("""SELECT d.id,s.id,d.sender,d.target,d.created_at,d.delivered_at,d.opened_at,d.expired
                             FROM scratchpad_deliveries d LEFT JOIN scratchpad s ON s.id=d.item_id"""):
        key, item, sender, target, created, delivered, opened, expired = row
        if (key < 1 or item is None or not isinstance(target, str) or not re.fullmatch(DEVICE_PATTERN, target)
                or not isinstance(sender, str) or (sender and not re.fullmatch(DEVICE_PATTERN, sender))
                or expired not in (0, 1) or (opened is not None and delivered is None)):
            raise ValueError(invalid)
        timestamp(created)
        for stamp in (delivered, opened):
            if stamp is not None:
                timestamp(stamp)

    row = db.execute("""SELECT state,started_at,duration_s,remaining_s,label,revision,updated_by,session_id,deadline
                        FROM focus_timer WHERE id=1""").fetchone()
    if row is None:
        raise ValueError(invalid)
    state, start, duration, remaining, label, revision, actor, session, deadline = row
    if (state not in ("idle", "running", "paused") or type(duration) is not int or not 1 <= duration <= 10800
            or not isinstance(remaining, (float, int)) or not 0 <= remaining < 253402300799
            or type(revision) is not int or not 0 <= revision < 2**63 - 1
            or (label is not None and (not isinstance(label, str) or len(label) > 520))
            or (actor is not None and not isinstance(actor, str))):
        raise ValueError(invalid)
    if state == "idle":
        if any(value is not None for value in (start, session, deadline, label)) or remaining != duration:
            raise ValueError(invalid)
    else:
        session_id(session)
        timestamp(start)
        if state == "running":
            if not isinstance(deadline, (float, int)) or not 0 <= deadline < 253402300799:
                raise ValueError(invalid)
            datetime.fromtimestamp(deadline, timezone.utc)
        elif deadline is not None:
            raise ValueError(invalid)


def copy_portable_database(source, directory, *, exporting=False):
    # Initialize an empty directory. Scratchpad startup also reconciles its uploads.
    store = Scratchpad(directory)
    store.initialize()
    health = HealthStore(store.connect, HealthConfig())
    for service in (health, LifeStore(store.connect, health.zone), ExpenseStore(store.connect, health.zone, None),
                    RatePins(store.connect, FinanceConfig()), DatedRateHistory(None, store.connect),
                    UsageLedger(store.connect), DeckStore(store.connect)):
        service.initialize()

    with closing(sqlite3.connect(store.database.resolve().as_uri(), uri=True)) as db, db:
        db.execute("PRAGMA journal_mode=DELETE")
        initialize_create_targets(db)
        AgentRegistry.migrate_enrollment(db, adopt_legacy=False)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("ATTACH DATABASE ? AS incoming", (source.resolve().as_uri() + "?mode=ro",))
        db.execute("BEGIN")
        deadline = monotonic() + 30
        if exporting:
            db.set_progress_handler(lambda: int(monotonic() > deadline), 10000)
        try:
            tables = {row[1]: row[2] for row in db.execute("PRAGMA incoming.table_list")}
            if (any(kind in {"view", "virtual", "shadow"} for kind in tables.values())
                    or db.execute("SELECT 1 FROM incoming.sqlite_schema WHERE type='trigger' LIMIT 1").fetchone()):
                raise ValueError("备份数据库包含不支持的对象")
            if REQUIRED_COLUMNS.keys() - tables.keys():
                raise ValueError("SQLite 文件缺少 Vitals 表")
            if not exporting and db.execute("PRAGMA incoming.integrity_check(1)").fetchone() != ("ok",):
                raise ValueError("SQLite 完整性校验失败")
            uploads = upload_manifest(db)
            for table, allowed in PORTABLE_COLUMNS.items():
                if table == "focus_timer" and table not in tables:
                    continue  # Preserve the initialized idle singleton for legacy backups.
                db.execute(f"DELETE FROM main.{table}")
                if table not in tables:
                    continue
                present = {row[1] for row in db.execute(f"PRAGMA incoming.table_info({table})")}
                if table in ("scratchpad_deliveries", "focus_timer", "focus_timer_imports") and set(allowed.split()) - present:
                    raise ValueError("SQLite 文件缺少 Vitals 字段")
                if REQUIRED_COLUMNS.get(table, set()) - present:
                    raise ValueError("SQLite 文件缺少 Vitals 字段")
                columns = ",".join(name for name in allowed.split() if name in present)
                if not columns:
                    raise ValueError("SQLite 文件缺少 Vitals 字段")
                db.execute(f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM incoming.{table} NOT INDEXED")
            validate_portable_state(db)
            if not exporting:
                db.execute("UPDATE alert_history SET origin=? WHERE origin=''", (uuid4().hex,))
            # A v3.1 backup only carries the hub layout in deck_layout.
            seed_deck_profiles(db)
            count, largest = db.execute("SELECT count(*), max(length(CAST(document AS BLOB))) FROM deck_profiles").fetchone()
            if count > MAX_PROFILES or largest > MAX_LAYOUT_BYTES:
                raise ValueError("Deck 布局超过大小限制")
            for (document,) in db.execute("SELECT document FROM deck_profiles"):
                try:
                    Layout.model_validate_json(document, context={"stored": True})
                except ValueError:
                    raise ValueError("Deck 场景配置无效") from None
            revision, = db.execute("SELECT revision FROM deck_layout WHERE id=1").fetchone()
            if type(revision) is not int or revision < 0:
                raise ValueError("Deck 布局版本无效")
            if not exporting:
                db.execute("UPDATE deck_layout SET revision=? WHERE id=1", (next_deck_revision(revision),))
            db.execute("UPDATE deck_layout SET document=(SELECT document FROM deck_profiles WHERE device_id='hub') WHERE id=1")
            if "sqlite_sequence" in tables:
                for table in AUTOINCREMENT_TABLES:
                    row = db.execute("SELECT seq FROM incoming.sqlite_sequence WHERE name=?", (table,)).fetchone()
                    if row is not None and type(row[0]) is int and row[0] >= 0:
                        # Empty tables can still have IDs already issued to clients.
                        db.execute("INSERT INTO main.sqlite_sequence(name,seq) SELECT ?,? WHERE NOT EXISTS "
                                   "(SELECT 1 FROM main.sqlite_sequence WHERE name=?)", (table, row[0], table))
                        db.execute("UPDATE main.sqlite_sequence SET seq=max(seq,?) WHERE name=?", (row[0], table))
        except sqlite3.OperationalError as error:
            if exporting and monotonic() > deadline:
                raise HTTPException(503, "备份 SQLite 超时，请稍后重试") from error
            raise
    return uploads


def retain_local_plugin_settings(live_path, restored_path):
    # Read machine-local settings and device identities at restart, after staging.
    with closing(sqlite3.connect(restored_path.resolve().as_uri(), uri=True)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("ATTACH DATABASE ? AS local", (live_path.resolve().as_uri() + "?mode=ro",))
        db.execute("BEGIN")
        if db.execute("SELECT 1 FROM local.sqlite_schema WHERE type='table' AND name='deck_layout'").fetchone():
            live = db.execute("SELECT revision FROM local.deck_layout WHERE id=1").fetchone()
            if live:
                successor = next_deck_revision(live[0])
                # The staged revision can equal the destination revision at rollover.
                db.execute("""UPDATE main.deck_layout SET revision=CASE WHEN revision=?
                              THEN ? ELSE max(revision,?) END WHERE id=1""", (live[0], successor, successor))
        initialize_plugin_tables(db)
        if db.execute("SELECT 1 FROM local.sqlite_schema WHERE type='table' AND name='calendar_create_targets'").fetchone():
            initialize_create_targets(db)
            db.execute("""INSERT OR REPLACE INTO main.calendar_create_targets(source,operation,child)
                          SELECT source,operation,child FROM local.calendar_create_targets""")
        for table, columns in LOCAL_SETTING_COLUMNS.items():
            if db.execute("SELECT 1 FROM local.sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute(f"INSERT OR REPLACE INTO main.{table} ({columns}) SELECT {columns} FROM local.{table}")
        columns = {row[1] for row in db.execute("PRAGMA local.table_info(agent_profiles)")}
        AgentRegistry.migrate_enrollment(db, adopt_legacy=False)
        if "snapshot" in columns:
            # After migration the local flag survives even when a portable restore
            # omitted this device's telemetry. Only pre-migration rows need a snapshot.
            legacy = "legacy_agent=1" if "legacy_agent" in columns else "snapshot IS NOT NULL"
            if "device_kind" in columns:
                legacy += " AND device_kind IS NULL"
            db.execute(f"INSERT INTO main.agent_profiles(device_id,legacy_agent) "
                       f"SELECT device_id,1 FROM local.agent_profiles WHERE {legacy} "
                       "ON CONFLICT(device_id) DO UPDATE SET legacy_agent=1")
        if "device_kind" in columns:
            # A NULL hash with a kind is a revocation, including for IDs absent from the backup.
            db.execute("""INSERT INTO main.agent_profiles(device_id,device_kind,device_name,device_token_hash)
                          SELECT device_id,device_kind,device_name,device_token_hash FROM local.agent_profiles
                          WHERE device_kind IS NOT NULL
                          ON CONFLICT(device_id) DO UPDATE SET device_kind=excluded.device_kind,
                              device_name=excluded.device_name, device_token_hash=excluded.device_token_hash""")
            db.execute("UPDATE main.agent_profiles SET snapshot=NULL,last_seen=NULL WHERE device_kind='viewer'")
