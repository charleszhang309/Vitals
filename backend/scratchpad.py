"""将暂存箱元信息存入 SQLite，将文件保存在本地。"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
import stat
from threading import Lock
from typing import Annotated, BinaryIO, Literal
from urllib.parse import quote
from uuid import uuid4

from anyio import CancelScope
from fastapi import APIRouter, Header, HTTPException, Path as PathParam, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from python_multipart.exceptions import MultipartParseError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse

from mac_agent.clipboard_transfer import sniff_image_type
from . import scratchpad_receipts
from .monitor import AlertEvent, utc_now


logger = logging.getLogger(__name__)
CHUNK = 64 * 1024
PREVIEW_LIMIT = 15_000_000
STORED_FILE = re.compile(r"([0-9a-f]{32})(\.(?:part|deleting))?")
STORAGE_KEY = re.compile(r"[0-9a-f]{32}")
MEDIA_TYPE = re.compile(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+")
PREVIEW_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp", "image/x-icon"}
PUBLIC_FIELDS = "id, kind, text, filename, size_bytes, mime_type, image_type, created_at, pinned"
ItemID = Annotated[int, PathParam(ge=1, le=2**63 - 1)]


def check_local_path(path, *, directory=False, missing_ok=False):
    try:
        status = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    is_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (not is_type(status.st_mode)
            or getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("数据路径包含链接或不支持的文件类型")
    return status


def clean_filename(value: str) -> str:
    filename = PureWindowsPath(value).name
    filename = "".join(char for char in filename if char.isprintable())[:255].strip()
    return filename if filename and filename not in {".", ".."} else "upload"


def content_disposition(filename: str, inline: bool) -> str:
    path = PureWindowsPath(filename)
    fallback = re.sub(r"[^A-Za-z0-9_. -]", "", path.stem).strip(" .") or "download"
    if re.fullmatch(r"\.[A-Za-z0-9]+", path.suffix):
        fallback += path.suffix
    kind = "inline" if inline else "attachment"
    encoded = quote(filename, safe="")
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


class TextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=20000)


class PinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pinned: bool = Field(strict=True)


class RetentionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    retention_days: Literal[3, 7, 30] | None


def public_item(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["pinned"] = bool(item["pinned"])
    item["image_type"] = item["image_type"] or None
    item.pop("storage_key", None)
    return item


class UploadTooLarge(MultiPartException):
    pass


class Scratchpad:
    def __init__(self, data_dir: Path):
        self.database = data_dir / "app.db"
        self.uploads = data_dir / "uploads"
        self.files_lock = Lock()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def initialize(self):
        # Restore publishes its replacement database before this startup step.
        self.clear_generation = uuid4().hex
        self.uploads.parent.mkdir(parents=True, exist_ok=True)
        check_local_path(self.uploads.parent, directory=True)
        self.uploads.mkdir(parents=True, exist_ok=True)
        check_local_path(self.uploads, directory=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS alert_history (
                    id INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    target TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    origin TEXT NOT NULL DEFAULT ''
                )
            """)
            scratchpad_receipts.initialize(db)
            alert_columns = {row[1] for row in db.execute("PRAGMA table_info(alert_history)")}
            for column in ("threshold", "sample_interval"):
                if column not in alert_columns:
                    db.execute(f"ALTER TABLE alert_history ADD COLUMN {column} REAL")
            if "readings" not in alert_columns:
                db.execute("ALTER TABLE alert_history ADD COLUMN readings TEXT")
            if "origin" not in alert_columns:
                # Older hubs could already contain restored rows with no machine identity.
                db.execute("ALTER TABLE alert_history ADD COLUMN origin TEXT NOT NULL DEFAULT 'legacy'")
            db.execute("CREATE INDEX IF NOT EXISTS alert_history_created_at ON alert_history(created_at)")
            db.execute("""CREATE INDEX IF NOT EXISTS alert_device_time ON alert_history
                          (device_id,kind,created_at,id,origin,target,sample_interval)""")
            db.execute("DROP INDEX IF EXISTS alert_context_series")
            db.execute("""
                CREATE TABLE IF NOT EXISTS scratchpad (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL CHECK (kind IN ('text', 'file')),
                    text TEXT,
                    filename TEXT,
                    size_bytes INTEGER,
                    mime_type TEXT,
                    image_type TEXT,
                    storage_key TEXT UNIQUE,
                    created_at TEXT NOT NULL,
                    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1))
                )
            """)
            scratchpad_columns = {row["name"] for row in db.execute("PRAGMA table_info(scratchpad)")}
            if "pinned" not in scratchpad_columns:
                db.execute("ALTER TABLE scratchpad ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1))")
            if "image_type" not in scratchpad_columns:
                db.execute("ALTER TABLE scratchpad ADD COLUMN image_type TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS scratchpad_order ON scratchpad(pinned DESC, created_at DESC, id DESC)")
            db.execute("""CREATE TABLE IF NOT EXISTS ai_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS ai_briefings (
                date TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                bark_attempted_at TEXT,
                health_fingerprint TEXT
            )""")
            briefing_columns = {row["name"] for row in db.execute("PRAGMA table_info(ai_briefings)")}
            for column in ("bark_attempted_at", "health_fingerprint"):
                if column not in briefing_columns:
                    db.execute(f"ALTER TABLE ai_briefings ADD COLUMN {column} TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS media_lyrics (
                cache_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                expires_at REAL NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS media_lyrics_expiry ON media_lyrics(expires_at)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS scratchpad_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    retention_days INTEGER CHECK (retention_days IN (3, 7, 30))
                )
            """)
            db.execute("INSERT OR IGNORE INTO scratchpad_settings(id) VALUES (1)")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_profiles (
                device_id TEXT PRIMARY KEY, alias TEXT, snapshot TEXT, last_seen TEXT, receipt_session_hash TEXT
            )""")
            if "receipt_session_hash" not in {row["name"] for row in db.execute("PRAGMA table_info(agent_profiles)")}:
                db.execute("ALTER TABLE agent_profiles ADD COLUMN receipt_session_hash TEXT")
            keys = {row[0] for row in db.execute("SELECT storage_key FROM scratchpad WHERE kind = 'file'")}
        # 恢复上次中断的删除，清理操作中断留下的临时文件。
        for path in self.uploads.iterdir():
            match = STORED_FILE.fullmatch(path.name)
            if not match:
                continue
            key, suffix = match.groups()
            path = self.attachment_path(key, suffix or "")
            original = self.attachment_path(key)
            if suffix == ".deleting" and key in keys and not original.exists():
                path.replace(original)
            elif suffix is not None or key not in keys:
                self.remove_file(path)

    def attachment_path(self, key, suffix="") -> Path:
        if not isinstance(key, str) or not STORAGE_KEY.fullmatch(key) or suffix not in {"", ".part", ".deleting"}:
            raise HTTPException(409, "中转站文件索引无效")
        path = self.uploads / (key + suffix)
        try:
            check_local_path(self.uploads.parent, directory=True)
            check_local_path(self.uploads, directory=True)
            check_local_path(path, missing_ok=True)
        except ValueError as error:
            raise HTTPException(409, "中转站文件路径无效") from error
        return path

    @staticmethod
    def remove_file(path: Path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("暂存文件清理失败，将在下次启动时重试: %s", path.name)

    def list_items(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                f"SELECT {PUBLIC_FIELDS}, storage_key FROM scratchpad ORDER BY pinned DESC, created_at DESC, id DESC"
            ).fetchall()
        items = []
        detected = []
        for row in rows:
            item = public_item(row)
            if row["kind"] == "file" and row["image_type"] is None:
                try:
                    with self.attachment_path(row["storage_key"]).open("rb") as source:
                        item["image_type"] = sniff_image_type(source)
                except (OSError, HTTPException):
                    pass
                else:
                    # An empty string records a completed sniff for a non-image.
                    detected.append((item["image_type"] or "", row["id"], row["storage_key"]))
            items.append(item)
        if detected:
            with self.connect() as db:
                db.executemany(
                    "UPDATE scratchpad SET image_type = ? WHERE id = ? AND storage_key = ? AND image_type IS NULL",
                    detected,
                )
        return items

    def set_pin(self, item_id: int, pinned: bool | None) -> dict:
        with self.connect() as db:
            cursor = db.execute("UPDATE scratchpad SET pinned = COALESCE(?, 1 - pinned) WHERE id = ?", (pinned, item_id))
            if not cursor.rowcount:
                raise HTTPException(404, "中转站记录不存在")
            return public_item(db.execute(f"SELECT {PUBLIC_FIELDS} FROM scratchpad WHERE id = ?", (item_id,)).fetchone())

    def get_text(self, item_id: int) -> str:
        with self.connect() as db:
            item = db.execute("SELECT text FROM scratchpad WHERE id = ? AND kind = 'text'", (item_id,)).fetchone()
            if item is None:
                raise HTTPException(404, "中转站文本不存在")
            return item["text"]

    def retention_days(self) -> int | None:
        with self.connect() as db:
            return db.execute("SELECT retention_days FROM scratchpad_settings WHERE id = 1").fetchone()[0]

    def set_retention(self, days: int | None):
        with self.connect() as db:
            db.execute("UPDATE scratchpad_settings SET retention_days = ? WHERE id = 1", (days,))

    def add_text(self, text: str) -> dict:
        with self.connect() as db:
            cursor = db.execute("INSERT INTO scratchpad (kind, text, created_at) VALUES ('text', ?, ?)", (text, utc_now()))
            return public_item(db.execute(f"SELECT {PUBLIC_FIELDS} FROM scratchpad WHERE id = ?", (cursor.lastrowid,)).fetchone())

    def add_file(self, source: BinaryIO, filename: str, size: int, mime_type: str) -> dict:
        key = uuid4().hex
        temporary = self.attachment_path(key, ".part")
        final = self.attachment_path(key)
        moved = False
        try:
            image_type = sniff_image_type(source) or ""
            with temporary.open("xb") as target:
                shutil.copyfileobj(source, target, CHUNK)
            with self.files_lock, self.connect() as db:
                cursor = db.execute("""
                    INSERT INTO scratchpad (kind, filename, size_bytes, mime_type, image_type, storage_key, created_at)
                    VALUES ('file', ?, ?, ?, ?, ?, ?)
                """, (filename, size, mime_type, image_type, key, utc_now()))
                temporary.rename(final)
                moved = True
                item = public_item(db.execute(f"SELECT {PUBLIC_FIELDS} FROM scratchpad WHERE id = ?", (cursor.lastrowid,)).fetchone())
        except (OSError, sqlite3.Error):
            self.remove_file(temporary)
            if moved:
                self.remove_file(final)
            raise
        return item

    def open_file(self, item_id: int) -> tuple[sqlite3.Row, BinaryIO]:
        with self.files_lock, self.connect() as db:
            row = db.execute("SELECT * FROM scratchpad WHERE id = ? AND kind = 'file'", (item_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "中转站文件不存在")
            try:
                return row, self.attachment_path(row["storage_key"]).open("rb")
            except FileNotFoundError as error:
                raise HTTPException(404, "中转站文件已缺失") from error

    def delete(self, item_id: int):
        if not self._delete(item_id):
            raise HTTPException(404, "中转站记录不存在")

    def clear_preview(self) -> dict:
        with self.connect() as db:
            rows = db.execute("SELECT id,kind,size_bytes FROM scratchpad WHERE pinned=0").fetchall()
        return {"count": len(rows), "bytes": sum(row["size_bytes"] for row in rows if row["kind"] == "file"),
                "ids": [str(row["id"]) for row in rows], "generation": self.clear_generation}

    def clear(self, ids: list[Annotated[int, Field(ge=1, le=2**63 - 1)]],
              generation: Annotated[str, Header(alias="X-Scratchpad-Generation")]) -> dict:
        freed = 0
        with self._deletion_transaction() as (db, tombstones):
            if generation != self.clear_generation:
                raise HTTPException(409, "中转站已重新载入，请重新预览清理内容。")
            rows = db.execute("""SELECT id,kind,storage_key,size_bytes FROM scratchpad WHERE pinned=0
                                 AND id IN (SELECT value FROM json_each(?))""", (json.dumps(ids),)).fetchall()
            for row in rows:
                self._delete_row(db, row, tombstones)
                if row["kind"] == "file":
                    freed += row["size_bytes"] or 0
        return {"deleted": len(rows), "freed_bytes": freed}

    def record_alerts(self, alerts: list[AlertEvent], device_id: str):
        with self.connect() as db:
            db.executemany("""INSERT INTO alert_history (kind, title, message, target, device_id, created_at, threshold, sample_interval, readings, origin)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '')""",
                           [(event["type"], event["title"], event["message"], event.target,
                             device_id, event["timestamp"], event.threshold, event.interval,
                             json.dumps(event.readings, ensure_ascii=False) if hasattr(event, "readings") else None)
                            for event in alerts])

    def alert_history(self, days: int, limit: int):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="milliseconds")
        with self.connect() as db:
            rows = db.execute("""SELECT id, kind, title, message, target, device_id, created_at
                FROM alert_history WHERE created_at >= ? ORDER BY created_at DESC, id DESC LIMIT ?""", (cutoff, limit))
            return [dict(row) for row in rows]

    def clear_alert_history(self):
        with self.connect() as db:
            db.execute("DELETE FROM alert_history")

    def recent_alert_summary(self, now: datetime):
        now = now.astimezone(timezone.utc)
        cutoff = (now - timedelta(days=1)).isoformat(timespec="milliseconds")
        with self.connect() as db:
            rows = db.execute("""
                SELECT kind, count, message AS latest_message FROM (
                    SELECT kind, message, created_at, id, COUNT(*) OVER (PARTITION BY kind) AS count,
                        ROW_NUMBER() OVER (PARTITION BY kind ORDER BY created_at DESC, id DESC) AS rank
                    FROM alert_history WHERE created_at BETWEEN ? AND ?
                ) WHERE rank = 1 ORDER BY created_at DESC, id DESC LIMIT 5
            """, (cutoff, now.isoformat(timespec="milliseconds")))
            return [dict(row) for row in rows]

    def cleanup(self, now: datetime | None = None) -> int:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        alert_cutoff = (now - timedelta(days=30)).isoformat(timespec="milliseconds")
        with self.connect() as db:
            db.execute("DELETE FROM alert_history WHERE created_at < ?", (alert_cutoff,))
        days = self.retention_days()
        if days is None:
            return 0
        cutoff = (now - timedelta(days=days)).isoformat(timespec="milliseconds")
        with self.connect() as db:
            ids = [row[0] for row in db.execute("SELECT id FROM scratchpad WHERE pinned = 0 AND created_at < ?", (cutoff,))]
        removed = 0
        for item_id in ids:
            try:
                removed += self._delete(item_id, cutoff, days)
            except HTTPException as error:
                if error.status_code != 409:
                    raise
                # Windows 上正在下载的文件留到下一轮重试。
        return removed

    def _delete(self, item_id: int, cutoff: str | None = None, days: int | None = None) -> bool:
        with self._deletion_transaction() as (db, tombstones):
            row = db.execute("SELECT id, kind, storage_key, pinned, created_at FROM scratchpad WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return False
            if cutoff is not None:
                active = db.execute("SELECT retention_days FROM scratchpad_settings WHERE id = 1").fetchone()[0]
                if active != days or row["pinned"] or row["created_at"] >= cutoff:
                    return False
            self._delete_row(db, row, tombstones)
        return True

    @contextmanager
    def _deletion_transaction(self):
        with self.files_lock:
            tombstones = []
            try:
                with self.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db, tombstones
            except Exception:
                for original, tombstone in tombstones:
                    try:
                        tombstone.replace(original)
                    except OSError:
                        logger.warning("暂存文件恢复失败，将在下次启动时重试: %s", tombstone.name)
                raise
            for _, tombstone in tombstones:
                self.remove_file(tombstone)

    def _delete_row(self, db, row, tombstones):
        if row["kind"] == "file":
            original = self.attachment_path(row["storage_key"])
            destination = self.attachment_path(row["storage_key"], ".deleting")
            try:
                tombstones.append((original, original.rename(destination)))
            except FileNotFoundError:
                pass
            except PermissionError as error:
                raise HTTPException(409, "文件正在使用或无法移动，请稍后重试") from error
        elif row["kind"] != "text" or row["storage_key"] is not None:
            raise HTTPException(409, "中转站记录无效")
        db.execute("DELETE FROM scratchpad_deliveries WHERE item_id=?", (row["id"],))
        db.execute("DELETE FROM scratchpad WHERE id = ?", (row["id"],))


class FileStream(StreamingResponse):
    def __init__(self, store: Scratchpad, item_id: int, download: bool, preview: bool = False):
        self.store = store
        self.item_id = item_id
        self.download = download
        self.preview = preview
        self._file: BinaryIO | None = None
        self._file_lock = Lock()
        self._closed = False
        self._iterator = self._chunks()
        super().__init__(self._iterator)

    def _open(self) -> tuple[sqlite3.Row, int]:
        with self._file_lock:
            # 如果请求在工作线程取得锁之前取消，不能再打开文件。
            if self._closed:
                raise ClientDisconnect()
            row, self._file = self.store.open_file(self.item_id)
            return row, os.fstat(self._file.fileno()).st_size

    def _read(self) -> bytes:
        with self._file_lock:
            return self._file.read(CHUNK) if self._file is not None else b""

    def _is_pdf(self) -> bool:
        with self._file_lock:
            if self._file is None:
                return False
            header = self._file.read(8)
            self._file.seek(0)
            return bool(re.fullmatch(rb"%PDF-[0-9]\.[0-9]", header))

    def _close(self):
        # 即使 ASGI 任务先取消，关闭也会等待工作线程完成当前读取。
        with self._file_lock:
            self._closed = True
            if self._file is not None:
                self._file.close()
                self._file = None

    async def _close_stream(self):
        with CancelScope(shield=True):
            await run_in_threadpool(self._close)

    async def _chunks(self):
        try:
            while chunk := await run_in_threadpool(self._read):
                yield chunk
        finally:
            await self._close_stream()

    async def __call__(self, scope, receive, send):
        try:
            # 把打开操作延迟到 ASGI 开始发送响应时，避免请求提前取消留下句柄。
            row, size = await run_in_threadpool(self._open)
            filename = clean_filename(row["filename"])
            pdf = (self.preview and not self.download and size <= PREVIEW_LIMIT
                   and PureWindowsPath(filename).suffix.lower() == ".pdf" and await run_in_threadpool(self._is_pdf))
            preview = pdf or (not self.download and row["mime_type"] in PREVIEW_TYPES)
            self.headers.update({
                "Content-Type": "application/pdf" if pdf else row["mime_type"] if preview else "application/octet-stream",
                "Content-Disposition": content_disposition(filename, preview),
                "Content-Length": str(size),
                "Content-Security-Policy": "default-src 'none'; frame-ancestors 'self'" if pdf else "sandbox; default-src 'none'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            })
            await super().__call__(scope, receive, send)
        except ClientDisconnect:
            pass
        finally:
            try:
                await self._iterator.aclose()
            finally:
                await self._close_stream()


class OpenReceipts(BaseModel):
    ids: list[Annotated[int, Field(gt=0, le=2**63 - 1)]] = Field(min_length=1, max_length=256)


class DeliveryTarget(BaseModel):
    target: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class ReceiptLogin(DeliveryTarget):
    code: str = Field(pattern=r"^[0-9a-f]{16}$")


RECEIPT_COOKIE = "vitals_scratchpad_session"


def scratchpad_router(store: Scratchpad, limit: int, *, agents=None, identify=lambda request: None,
                      on_change=lambda: None) -> APIRouter:
    router = APIRouter(prefix="/api/scratchpad", tags=["scratchpad"])

    @router.get("")
    async def list_items(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        device = identify(request)
        items = await run_in_threadpool(store.list_items)
        if device:
            response.headers["X-Vitals-Device-Id"] = device
            if await run_in_threadpool(scratchpad_receipts.attach, store, items, device):
                on_change()
        return items

    def actor(request):
        device = identify(request)
        if not device:
            raise HTTPException(403, "无法确认本机设备身份")
        return device

    @router.get("/recipients")
    def recipients(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return agents.recipients() if agents else []

    @router.post("/device-session", status_code=204)
    def device_session(payload: ReceiptLogin, request: Request):
        if agents is None:
            raise HTTPException(403, "无法确认本机设备身份")
        session = agents.redeem_receipt_code(payload.target, payload.code)
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
        response.set_cookie(RECEIPT_COOKIE, session, path="/api/scratchpad", httponly=True, samesite="strict",
                            secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https",
                            max_age=365 * 86400)
        return response

    @router.post("/{id}/deliveries", status_code=201)
    async def send_delivery(id: ItemID, payload: DeliveryTarget, request: Request):
        # An empty sender is outside the device ID alphabet and has no outbox.
        sender = actor(request) if request.headers.get("X-Vitals-Device-Id") else ""
        if payload.target != "hub" and (agents is None or not any(
                row["device_id"] == payload.target for row in agents.recipients())):
            raise HTTPException(404, "找不到该设备")
        result = await run_in_threadpool(scratchpad_receipts.send, store, id, sender, payload.target)
        on_change()
        return result if sender else {}

    @router.post("/{id}/deliveries/open", status_code=204)
    async def open_delivery(id: ItemID, payload: OpenReceipts, request: Request):
        if await run_in_threadpool(scratchpad_receipts.open_item, store, id, actor(request), payload.ids):
            on_change()
        return Response(status_code=204)

    @router.delete("/deliveries/{id}", status_code=204)
    async def cancel_delivery(id: ItemID, request: Request):
        await run_in_threadpool(scratchpad_receipts.cancel, store, id, actor(request))
        on_change()
        return Response(status_code=204)

    router.add_api_route("/clear/preview", store.clear_preview, methods=["GET"])
    router.add_api_route("/clear", store.clear, methods=["POST"])

    @router.get("/settings")
    def cleanup_settings():
        return {"retention_days": store.retention_days()}

    @router.patch("/settings")
    def update_cleanup(request: RetentionRequest):
        store.set_retention(request.retention_days)
        return {"retention_days": request.retention_days}

    @router.patch("/{id}/pin")
    def pin_item(id: ItemID, request: PinRequest | None = None):
        return store.set_pin(id, request.pinned if request is not None else None)

    @router.post("/text", status_code=201)
    def create_text(request: TextRequest):
        if not request.text.strip():
            raise HTTPException(422, "请输入文字")
        return store.add_text(request.text)

    @router.post("/file", status_code=201, openapi_extra={"requestBody": {"required": True, "content": {
        "multipart/form-data": {"schema": {"type": "object", "required": ["file"], "properties": {
            "file": {"type": "string", "format": "binary"},
        }}},
    }}})
    async def upload_file(request: Request):
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
            raise HTTPException(415, "请使用 multipart/form-data 上传文件")

        async def limited_stream():
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                # 预留表单头开销，同时限制无 Content-Length 的上传。
                if received > limit + CHUNK:
                    raise UploadTooLarge("文件超过大小限制")
                yield chunk

        try:
            form = await MultiPartParser(request.headers, limited_stream(), max_files=1, max_fields=0).parse()
        except UploadTooLarge as error:
            raise HTTPException(413, "文件超过大小限制") from error
        except (MultiPartException, MultipartParseError) as error:
            raise HTTPException(400, "上传表单无效") from error
        try:
            upload = form.get("file")
            if not isinstance(upload, UploadFile) or upload.size is None:
                raise HTTPException(422, "请在 file 字段上传文件")
            if upload.size > limit:
                raise HTTPException(413, "文件超过大小限制")
            filename = clean_filename(upload.filename or "")
            mime = (upload.content_type or "").partition(";")[0].strip().lower()
            if not MEDIA_TYPE.fullmatch(mime) or len(mime) > 127:
                mime = "application/octet-stream"
            return await run_in_threadpool(store.add_file, upload.file, filename, upload.size, mime)
        finally:
            await form.close()

    @router.get("/files/{id}", response_class=StreamingResponse)
    async def download_file(id: ItemID, download: bool = False, preview: bool = False):
        return FileStream(store, id, download, preview)

    @router.delete("/{id}", status_code=204)
    async def delete_item(id: ItemID):
        await run_in_threadpool(store.delete, id)
        on_change()
        return Response(status_code=204)

    return router
