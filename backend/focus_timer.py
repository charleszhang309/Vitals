"""A single revisioned focus timer, with one wake-up at its wall-clock deadline."""

import asyncio
import sqlite3
import time
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool


class TimerAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, strict=True)
    action: Literal["start", "pause", "resume", "stop", "extend"]
    duration_s: int | None = Field(default=None, ge=1, le=10800, strict=True)
    label: str | None = Field(default=None, max_length=520)


class LegacyTimer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, strict=True)
    session_id: UUID
    started_at: AwareDatetime
    deadline: AwareDatetime | None
    remaining_s: float | None = Field(default=None, ge=0, le=10800, allow_inf_nan=False)
    duration_s: int = Field(ge=1, le=10800, strict=True)
    label: str | None = Field(default=None, max_length=520)


def initialize_timer(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS focus_timer (
            id INTEGER PRIMARY KEY CHECK (id=1), state TEXT NOT NULL, started_at TEXT,
            duration_s INTEGER NOT NULL, remaining_s REAL NOT NULL, label TEXT,
            revision INTEGER NOT NULL, updated_by TEXT, session_id TEXT, deadline REAL
        );
        INSERT OR IGNORE INTO focus_timer VALUES (1,'idle',NULL,1800,1800,NULL,0,NULL,NULL,NULL);
        CREATE TABLE IF NOT EXISTS focus_timer_imports (session_id TEXT PRIMARY KEY);
    """)
    return db.execute("SELECT revision FROM focus_timer WHERE id=1").fetchone()[0]


def snapshot(row, now):
    result = {key: row[key] for key in
              ("state", "started_at", "duration_s", "remaining_s", "label", "revision", "updated_by")}
    if row["state"] == "running":
        result["remaining_s"] = max(0, row["deadline"] - now)
    return result


def idle(row):
    row.update(state="idle", started_at=None, remaining_s=row["duration_s"], label=None, session_id=None, deadline=None)


class FocusTimer:
    def __init__(self, store):
        self.store = store
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.deadline = None
        self.revision = 0
        self.listeners = set()

    def complete_if_due(self, db, row, now):
        if row["deadline"] is None or row["deadline"] > now:
            return
        completed = datetime.fromtimestamp(row["deadline"], timezone.utc)
        self.store.insert_focus(db, row["session_id"], max(1, (row["duration_s"] + 30) // 60),
                                completed, datetime.fromisoformat(row["started_at"]), row["label"])
        idle(row)
        row.update(revision=row["revision"] + 1, updated_by="timer")

    def transact(self, command, actor):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = dict(db.execute("SELECT * FROM focus_timer WHERE id=1").fetchone())
            revision = row["revision"]
            self.complete_if_due(db, row, now)

            status = 200
            if command is not None:
                if isinstance(command, LegacyTimer) and db.execute(
                    "SELECT 1 FROM focus_timer_imports WHERE session_id=? UNION ALL SELECT 1 FROM focus_sessions WHERE id=?",
                    (str(command.session_id), str(command.session_id)),
                ).fetchone():
                    # A lost acknowledgement can be retried even after the hub has moved on.
                    row["imported_session_id"] = str(command.session_id)
                    status = 409
                elif command.revision != row["revision"]:
                    status = 409
                else:
                    status = self.apply_command(db, row, command, now)
                    if status == 200:
                        row.update(revision=row["revision"] + 1, updated_by=actor)
                        if isinstance(command, LegacyTimer):
                            self.complete_if_due(db, row, now)
            changed = revision != row["revision"]
            if changed:
                db.execute("""UPDATE focus_timer SET state=:state, started_at=:started_at, duration_s=:duration_s,
                    remaining_s=:remaining_s, label=:label, revision=:revision, updated_by=:updated_by,
                    session_id=:session_id, deadline=:deadline WHERE id=1""", row)
            return row, status, changed

    @staticmethod
    def apply_command(db, row, command, now):
        state = row["state"]
        if isinstance(command, LegacyTimer):
            deadline = command.deadline.timestamp() if command.deadline else None
            if state != "idle":
                return 409
            started = command.started_at
            skew = max(0, started.timestamp() - now)
            paused = deadline is None
            if (paused != (command.remaining_s is not None) or skew > 300
                    or (paused and command.remaining_s > command.duration_s)
                    or (not paused and started.timestamp() > deadline)):
                return 422
            if skew:
                started = datetime.fromtimestamp(now, timezone.utc)
                if not paused:
                    deadline -= skew
            if not paused and deadline > now + command.duration_s + 2:
                return 422
            session = str(command.session_id)
            db.execute("INSERT INTO focus_timer_imports VALUES (?)", (session,))
            row.update(state="paused" if paused else "running", remaining_s=command.remaining_s if paused else command.duration_s,
                       session_id=session, started_at=started.isoformat(),
                       deadline=deadline, duration_s=command.duration_s, label=command.label)
        elif state == "paused" and (
            command.action == "resume" or
            (command.action == "start" and command.duration_s in (None, row["duration_s"]))
        ):
            row.update(state="running", deadline=now + row["remaining_s"])
        elif command.action == "start" and state in ("idle", "paused"):
            duration = command.duration_s or row["duration_s"]
            row.update(state="running", session_id=str(uuid4()), started_at=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                       duration_s=duration, remaining_s=duration, deadline=now + duration, label=command.label)
        elif command.action == "pause" and state == "running":
            row.update(state="paused", remaining_s=row["deadline"] - now, deadline=None)
        elif command.action == "stop" and state != "idle":
            idle(row)
        elif command.action == "extend" and state != "idle":
            extra = command.duration_s or 300
            if row["duration_s"] + extra > 10800:
                return 422
            row["duration_s"] += extra
            row["remaining_s"] += extra
            if state == "running":
                row["deadline"] += extra
        else:
            return 409
        return 200

    async def update(self, command=None, actor=None):
        async with self.lock:
            row, status, changed = await run_in_threadpool(self.transact, command, actor)
            self.revision = row["revision"]
            if self.deadline != row["deadline"]:
                self.deadline = row["deadline"]
                self.changed.set()
            if changed:
                for queue in self.listeners:
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait(row)
            result = snapshot(row, time.time())
            if status != 200:
                if "imported_session_id" in row:
                    result["imported_session_id"] = row["imported_session_id"]
                raise HTTPException(status, detail=result)
            return result

    async def run(self):
        backoff = 0.25
        while True:
            try:
                await self.update()
            except sqlite3.OperationalError as exc:
                if (getattr(exc, "sqlite_errorcode", 0) & 0xff) not in (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY):
                    raise
                await asyncio.sleep(backoff)
                backoff = min(5, backoff * 2)
                continue
            backoff = 0.25
            while True:
                self.changed.clear()
                delay = None if self.deadline is None else max(0, self.deadline - time.time())
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    break

    async def stream(self, send):
        queue = asyncio.Queue(maxsize=1)
        self.listeners.add(queue)
        try:
            while True:
                row = await queue.get()
                await asyncio.wait_for(send({"type": "focus_timer", **snapshot(row, time.time())}), timeout=5)
        finally:
            self.listeners.remove(queue)
