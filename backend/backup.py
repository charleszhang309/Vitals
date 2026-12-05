"""Online backup export and verified, restart-time restore."""

from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
import json
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Lock, Timer
from time import monotonic, sleep, time
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
from zlib import error as CompressionError

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.responses import FileResponse

from .ai_instructions import MAX_INSTRUCTIONS_BYTES, OVERRIDE_NAME, read_override
from .backup_database import copy_portable_database, retain_local_plugin_settings
from .config import GIB, MIB
from .deck_icons import ICON_FILENAME, MAX_ICON_BYTES, read_image
from .scratchpad import check_local_path
from .updates import APP_VERSION, semver_key

ARCHIVE_LIMIT = 4 * GIB
MEMBER_LIMIT = 2 * GIB
WALLPAPER_LIMIT = 10 * MIB
ENTRY_LIMIT = 50_000
PREVIEW_TTL = 900
ZIP_READ_LIMIT = 16 * MIB
CHUNK = 128 * 1024
UPLOAD = re.compile(r"uploads/[0-9a-f]{32}")
PORTABLE_MARKER = ".vitals-portable-restore"


def icon_archive_limit(name):
    # Older uploads bounded the input only. XML escaping can expand canonical SVGs.
    return MAX_ICON_BYTES * 8 if name.endswith(".svg") else MAX_ICON_BYTES


def checked_icon(path):
    check_local_path(path)
    with path.open("rb") as source:
        limit = icon_archive_limit(path.name)
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("备份 Deck 图标过大")
    try:
        canonical, extension = read_image(data, path.name)
    except HTTPException as error:
        raise ValueError("备份 Deck 图标无效") from error
    if canonical != data or f"{sha256(data).hexdigest()}.{extension}" != path.name:
        raise ValueError("备份 Deck 图标与文件名不一致")
    return data


def sanitize_restored_database(staged, work):
    with TemporaryDirectory(dir=work) as directory:
        clean = Path(directory)
        uploads = copy_portable_database(staged / "app.db", clean)
        if uploads != {f.name: check_local_path(f).st_size for f in (staged / "uploads").iterdir()}:
            raise ValueError("备份中的附件与 SQLite 文件索引不一致")
        (clean / "app.db").replace(staged / "app.db")


def check_plugin_members(directory, names):
    for name in names:
        child = Path(directory) / name
        check_local_path(child, directory=child.is_dir())
    return []


class ArchiveReader:
    def __init__(self, stream):
        self.stream = stream
        self.seek, self.tell, self.seekable = stream.seek, stream.tell, stream.seekable
        self.size = self.seek(0, os.SEEK_END)
        self.seek(0)

    def read(self, size=-1):
        # zipfile loads its central directory in one read, before member validation.
        remaining = self.size - self.tell()
        if (min(size, remaining) if size >= 0 else remaining) > ZIP_READ_LIMIT:
            raise HTTPException(413, "ZIP 目录超出大小上限")
        return self.stream.read(size)


class BackupDownload(FileResponse):
    def __init__(self, directory, path, filename):
        self.directory = directory
        super().__init__(path, filename=filename, media_type="application/zip",
                         headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.directory.cleanup()


def move_restore_directory(source: Path, destination: Path):
    deadline = monotonic() + 1
    while True:
        try:
            source.rename(destination)
            return
        except PermissionError as error:
            # A releasing file handle can briefly block directory renames on Windows.
            if getattr(error, "winerror", None) not in {5, 32} or monotonic() >= deadline:
                raise
            sleep(.05)


class Backups:
    def __init__(self, store, data_dir, wallpaper_lock, health_timezone="UTC"):
        self.store = store
        self.data_dir = data_dir
        self.work = data_dir.parent / "backups" / data_dir.name
        self.pending = self.work / "pending"
        self.wallpaper_lock = wallpaper_lock
        self.health_zone = ZoneInfo(health_timezone)
        self.restore_lock = Lock()
        self.preview_timer = None
        self.preview = None  # (token, monotonic deadline), protected by restore_lock

    @contextmanager
    def session(self):
        # A directory swap must never race another hub using these paths.
        self.work.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.work / "lock").open("a+b") as handle:
            try:
                if os.name == "nt":
                    import msvcrt

                    if not handle.tell():
                        handle.write(b"\0")
                        handle.flush()
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("此数据目录已被另一个 Vitals 实例使用") from exc
            # The session lock establishes sole ownership after a restart.
            self._sweep_previews()
            try:
                yield
            finally:
                with self.restore_lock:
                    self.preview = None
                    self._sweep_previews()

    @contextmanager
    def restore_on_startup(self):
        journal = self.work / "restore-phase"
        if not journal.exists() and not self.pending.is_dir():
            yield
            return

        def persist(phase):
            temporary = journal.with_suffix(".tmp")
            with temporary.open("w", encoding="ascii") as handle:
                json.dump([restore_id, had_live, phase], handle)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(journal)

        if journal.exists():
            restore_id, had_live, phase = json.loads(journal.read_text(encoding="ascii"))
            if not re.fullmatch(r"[0-9]{8}-[0-9a-f]{32}", restore_id) or phase not in {"install", "rollback"}:
                raise ValueError("Invalid restore journal")
        else:
            restore_id = f"{date.today():%Y%m%d}-{uuid4().hex}"
            had_live, phase = self.data_dir.exists(), "install"
            persist(phase)
        previous = self.work / f"previous-{restore_id}"
        failed = self.work / f"failed-{restore_id}"

        def rollback():
            if not failed.exists():
                candidate = self.pending if self.pending.exists() else self.data_dir
                move_restore_directory(candidate, failed)
            if previous.exists():
                move_restore_directory(previous, self.data_dir)
            journal.unlink()

        if phase == "rollback":
            rollback()
            yield
            return
        if had_live and not self.pending.exists() and not previous.is_dir():
            raise RuntimeError("Missing restore rollback directory")
        if self.pending.exists():
            if had_live and not previous.exists():
                move_restore_directory(self.data_dir, previous)
            try:
                move_restore_directory(self.pending, self.data_dir)
            except OSError:
                # Keep the staged restore and its journal available for another launch.
                if previous.exists() and not self.data_dir.exists():
                    move_restore_directory(previous, self.data_dir)
                raise
        try:
            marker = self.data_dir / PORTABLE_MARKER
            if not marker.exists():
                sanitize_restored_database(self.data_dir, self.work)
                marker.touch()
            if previous.exists():
                if check_local_path(previous / "app.db", missing_ok=True):
                    retain_local_plugin_settings(previous / "app.db", self.data_dir / "app.db")
                plugins = previous / "plugins"
                if check_local_path(plugins, directory=True, missing_ok=True):
                    shutil.copytree(plugins, self.data_dir / "plugins", dirs_exist_ok=True, ignore=check_plugin_members)
            yield
        except BaseException:
            persist("rollback")
            rollback()
            raise
        journal.unlink()
        marker.unlink(missing_ok=True)

    def export(self):
        with self.restore_lock:
            return self._export()

    def maintenance(self, *, idle):
        """The service session owns this data directory. Never overlap a staged restore or export."""
        if not self.restore_lock.acquire(blocking=False):
            return
        try:
            self._sweep_previews()
            if self.pending.exists():
                return
            with self.store.connect() as db:
                db.execute("PRAGMA busy_timeout = 100")
                now = int(time())
                db.execute("DELETE FROM media_lyrics WHERE expires_at <= ?", (now,))
                cutoff = now // 3600 * 3600 - 48 * 3600
                lost_quote = db.execute("""SELECT 1 FROM rate_snapshots GROUP BY base,target
                                           HAVING MAX(hour) < ? LIMIT 1""", (cutoff,)).fetchone()
                db.execute("DELETE FROM rate_snapshots WHERE hour < ?", (cutoff,))
                if lost_quote and db.execute("SELECT 1 FROM sqlite_schema WHERE name='expense_revision'").fetchone():
                    db.execute("UPDATE expense_revision SET token=lower(hex(randomblob(16))) WHERE id=1")
                db.commit()
                db.execute("PRAGMA optimize")
                if idle:
                    page_size = db.execute("PRAGMA page_size").fetchone()[0]
                    free = db.execute("PRAGMA freelist_count").fetchone()[0] * page_size
                    size = db.execute("PRAGMA page_count").fetchone()[0] * page_size
                    if free >= max(64 * MIB, size // 4) and shutil.disk_usage(self.data_dir).free > 2 * size:
                        db.execute("VACUUM")
            if idle and self.data_dir.name == "data" and self.data_dir.parent.name == "org.vitals.desktop":
                self.prune_upgrade_backups()
        finally:
            self.restore_lock.release()

    def prune_upgrade_backups(self):
        root = self.work.parent
        check_local_path(root, directory=True)
        backups = []
        for path in root.iterdir():
            match = re.fullmatch(r"pre-v\d+\.\d+\.\d+-(\d{8}-\d{6})", path.name)
            if match:
                try:
                    check_local_path(path, directory=True)
                except (ValueError, FileNotFoundError):
                    continue
                backups.append((match[1], path))
        for _, path in sorted(backups, reverse=True)[3:]:
            check_local_path(path, directory=True)
            shutil.rmtree(path)

    def _export(self):
        self.work.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = TemporaryDirectory(prefix="export-", dir=self.work)
        root = Path(directory.name)
        try:
            target = root / "app.db"
            archive = root / "backup.zip"
            check_local_path(self.data_dir, directory=True)
            check_local_path(self.store.database)
            check_local_path(self.store.uploads, directory=True)
            with self.store.files_lock:
                uploads = copy_portable_database(self.store.database, root, exporting=True)
                with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=1) as output:
                    output.comment = json.dumps({"created_at": datetime.now(timezone.utc).isoformat(),
                                                 "archive_format": 1, "version": APP_VERSION}).encode()
                    total = 0

                    def add(path, name, limit, expected=None):
                        nonlocal total
                        status = check_local_path(path)
                        if expected is not None and status.st_size != expected:
                            raise HTTPException(409, "备份源中有无效文件")
                        total += status.st_size
                        if status.st_size > limit or total >= ARCHIVE_LIMIT:
                            raise HTTPException(413, "备份超过文件大小上限")
                        output.write(path, name)

                    instructions = self.data_dir / OVERRIDE_NAME
                    customized = read_override(instructions) is not None
                    if len(uploads) + 2 + customized > ENTRY_LIMIT:
                        raise HTTPException(413, "备份文件数超出上限")
                    add(target, "app.db", MEMBER_LIMIT)
                    if customized:
                        add(instructions, OVERRIDE_NAME, MAX_INSTRUCTIONS_BYTES)
                    for key, size in uploads.items():
                        add(self.store.attachment_path(key), f"uploads/{key}", MEMBER_LIMIT, size)
                    icons = self.data_dir / "deck_icons"
                    if check_local_path(icons, directory=True, missing_ok=True):
                        for path in icons.iterdir():
                            if ICON_FILENAME.fullmatch(path.name):
                                if len(output.filelist) + 2 > ENTRY_LIMIT:
                                    raise HTTPException(413, "备份文件数超出上限")
                                data = checked_icon(path)
                                total += len(data)
                                if total > ARCHIVE_LIMIT:
                                    raise HTTPException(413, "备份超过文件大小上限")
                                output.writestr(f"deck_icons/{path.name}", data)
                    with self.wallpaper_lock:
                        wallpaper = self.data_dir / "wallpaper.webp"
                        if wallpaper.exists() or wallpaper.is_symlink():
                            add(wallpaper, "wallpaper.webp", WALLPAPER_LIMIT)
            if archive.stat().st_size > ARCHIVE_LIMIT:
                raise HTTPException(413, "备份包超过大小上限")
            return BackupDownload(directory, archive, f"vitals-backup-{date.today():%Y%m%d}.zip")
        except BaseException:
            directory.cleanup()
            raise

    def _sweep_previews(self):
        if self.preview and monotonic() >= self.preview[1]:
            self.preview = None
        if not self.preview and self.preview_timer:
            self.preview_timer.cancel()
            self.preview_timer = None
        active = f"preview-{self.preview[0].hex}" if self.preview else None
        clean = True
        try:
            for path in self.work.glob("preview-*"):
                if path.name == active or not re.fullmatch(r"preview-[0-9a-f]{32}", path.name):
                    continue
                try:
                    check_local_path(path, directory=True)
                    shutil.rmtree(path)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    # The token is already invalid. Retry locked trees on the next sweep.
                    clean = False
        except OSError:
            clean = False
        return clean

    def finish_preview(self, token, *, restore=False, expiry=False):
        with self.restore_lock:
            if not self.preview or token != self.preview[0]:
                if expiry:
                    return
                self._sweep_previews()
                raise HTTPException(404, "备份预览已失效")
            _, deadline = self.preview
            if restore and monotonic() < deadline:
                if self.pending.exists():
                    raise HTTPException(409, "已有待恢复的备份，请先重启 Vitals")
                try:
                    (self.work / f"preview-{token.hex}").rename(self.pending)
                except OSError as error:
                    raise HTTPException(409, "备份暂存目录正在使用，请稍后重试") from error
                self.preview = None
                self._sweep_previews()
                return
            self.preview = None
            self._sweep_previews()
            if restore:
                raise HTTPException(410, "备份预览已失效")

    def stage(self, stream, *, inspect=False):
        from PIL import Image

        self.work.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.restore_lock, TemporaryDirectory(prefix="restore-", dir=self.work) as directory:
            if self.pending.exists():
                raise HTTPException(409, "已有待恢复的备份，请先重启 Vitals")
            self.preview = None
            if not self._sweep_previews():
                raise HTTPException(409, "备份暂存目录正在使用，请稍后重试")
            staged = Path(directory) / "data"
            staged.mkdir(mode=0o700)
            (staged / "uploads").mkdir()
            (staged / "deck_icons").mkdir()
            with ZipFile(ArchiveReader(stream)) as archive:
                total_bytes = sum(entry.file_size for entry in archive.infolist())
                if total_bytes > ARCHIVE_LIMIT:
                    raise HTTPException(413, "解压大小超过备份上限")
                # Sanitizing builds a second database while the extracted archive is still present.
                database_bytes = sum(entry.file_size for entry in archive.infolist() if entry.filename == "app.db")
                if total_bytes + database_bytes > shutil.disk_usage(self.work).free:
                    raise HTTPException(507, "备份暂存空间不足")
                extract_backup(archive, staged)
                manifest = archive.comment
            sanitize_restored_database(staged, self.work)
            for icon in (staged / "deck_icons").iterdir():
                checked_icon(icon)
            if (wallpaper := staged / "wallpaper.webp").is_file():
                with Image.open(wallpaper, formats=["WEBP"]) as image:
                    if max(image.size) > 2560 or getattr(image, "n_frames", 1) != 1:
                        raise ValueError("备份壁纸无效")
                    image.load()
            (staged / PORTABLE_MARKER).touch()
            if inspect:
                contents = inspect_contents(staged, manifest, total_bytes, self.health_zone)
                token = uuid4()
                staged.rename(self.work / f"preview-{token.hex}")
                self.preview = (token, monotonic() + PREVIEW_TTL)
                self.preview_timer = Timer(PREVIEW_TTL, self.finish_preview, (token,), {"expiry": True})
                self.preview_timer.daemon = True
                self.preview_timer.start()
                return {"stage_id": str(token), **contents}
            staged.rename(self.pending)


def inspect_contents(staged, manifest, total_bytes, health_zone):
    created = version = None
    archive_format = None
    newer = False
    try:
        meta = json.loads(manifest) if manifest else {}
        if isinstance(meta, dict):
            archive_format = meta.get("archive_format")
            newer = type(archive_format) is int and archive_format > 1
            if isinstance(meta.get("created_at"), str):
                created = datetime.fromisoformat(meta["created_at"]).isoformat()
            if meta.get("version"):
                newer = newer or semver_key(meta["version"]) > semver_key(APP_VERSION)
                version = meta["version"]
    except (ValueError, TypeError, RecursionError):
        pass
    queries = {
        "expenses": "count(*) FROM expenses", "tasks": "count(*) FROM todos WHERE deleted=0",
        "habits": "count(*) FROM habits", "scratchpad": "count(*) FROM scratchpad",
        "file_bytes": "coalesce(sum(size_bytes),0) FROM scratchpad WHERE kind='file'",
        "layouts": "count(*) FROM deck_profiles", "health_days": "count(DISTINCT health_day(at)) FROM health_samples",
        "alerts": "count(*) FROM alert_history",
        "settings": "(EXISTS(SELECT 1 FROM scratchpad_settings WHERE retention_days IS NOT NULL) OR "
                    "EXISTS(SELECT 1 FROM expense_settings) OR EXISTS(SELECT 1 FROM rate_pins))",
    }
    # Portable archives exclude local plugin code and credentials.
    counts = {"plugins": 0}
    deadline = monotonic() + 5
    with closing(sqlite3.connect((staged / "app.db").resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        db.create_function("health_day", 1, lambda at: datetime.fromisoformat(at).astimezone(health_zone).date().isoformat())
        db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        for name, query in queries.items():
            if monotonic() >= deadline:
                break
            try:
                counts[name] = db.execute("SELECT " + query).fetchone()[0]
            except sqlite3.Error:
                continue
    return {"created_at": created, "version": version, "newer": newer, "total_bytes": total_bytes,
            "legacy_format": type(archive_format) is not int or archive_format < 1, "counts": counts, "partial": not queries.keys() <= counts.keys()}


def extract_backup(archive, target):
    entries = archive.infolist()
    if len(entries) > ENTRY_LIMIT:
        raise HTTPException(413, "备份文件数超出上限")
    seen, total = set(), 0
    for entry in entries:
        name = entry.filename
        kind = stat.S_IFMT(entry.external_attr >> 16)
        directory = name in {"uploads/", "deck_icons/"} and kind in (0, stat.S_IFDIR)
        icon = name.startswith("deck_icons/") and ICON_FILENAME.fullmatch(name[len("deck_icons/"):])
        regular = (name in {"app.db", "wallpaper.webp", OVERRIDE_NAME}
                   or UPLOAD.fullmatch(name) or icon) and kind in (0, stat.S_IFREG)
        if (name in seen or entry.orig_filename != name or not (directory or regular)
                or entry.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or entry.flag_bits & 1 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
            raise ValueError("备份包包含不允许的路径、重复项或文件类型")
        seen.add(name)
        limit = icon_archive_limit(name) if icon else WALLPAPER_LIMIT if name == "wallpaper.webp" else MEMBER_LIMIT
        if name == OVERRIDE_NAME:
            limit = MAX_INSTRUCTIONS_BYTES
        total += entry.file_size
        if entry.file_size > limit or total > ARCHIVE_LIMIT:
            raise HTTPException(413, "解压大小超过备份上限")
        if directory:
            if entry.file_size:
                raise ValueError("无效的 ZIP 目录项")
            continue
        with archive.open(entry) as incoming, (target / name).open("xb") as outgoing:
            remaining = entry.file_size
            while chunk := incoming.read(CHUNK):
                remaining -= len(chunk)
                if remaining < 0:
                    raise HTTPException(413, "解压大小与备份目录不一致")
                outgoing.write(chunk)
            if remaining:
                raise ValueError("备份成员不完整")
    if "app.db" not in seen:
        raise ValueError("备份包缺少 app.db")
    if OVERRIDE_NAME in seen:
        read_override(target / OVERRIDE_NAME)


class BodyTooLarge(MultiPartException):
    pass


def backup_router(backups):
    router = APIRouter(prefix="/api/system", tags=["system"])

    @router.get("/backup")
    def export():
        try:
            return backups.export()
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise HTTPException(409, "当前数据无法生成一致的备份") from exc

    @router.delete("/backup/inspect/{token}", status_code=204)
    def cancel_preview(token: UUID):
        backups.finish_preview(token)

    @router.post("/backup/restore/{token}", status_code=202)
    def restore_preview(token: UUID):
        backups.finish_preview(token, restore=True)
        return {"restart_required": True, "message": "备份已校验，重启 Vitals 后恢复生效。"}

    @router.post("/backup/inspect")
    @router.post("/backup/restore", status_code=202)
    async def restore(request: Request):
        from PIL import Image

        inspect = request.url.path.endswith("/inspect")
        kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if kind not in {"application/zip", "application/octet-stream", "multipart/form-data"}:
            raise HTTPException(415, "请上传 ZIP 备份")
        limit = ARCHIVE_LIMIT + (CHUNK if kind == "multipart/form-data" else 0)
        length = request.headers.get("content-length", "")
        if length.isdecimal() and int(length) > limit:
            raise HTTPException(413, "备份包超过大小上限")

        async def body():
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise BodyTooLarge("备份包超过大小上限")
                yield chunk

        try:
            if kind == "multipart/form-data":
                form = await MultiPartParser(request.headers, body(), max_files=1, max_fields=0).parse()
                try:
                    upload = form.get("file")
                    if not isinstance(upload, UploadFile) or not (upload.filename or "").lower().endswith(".zip"):
                        raise ValueError("请在 file 字段上传 .zip 备份")
                    if upload.size is None or upload.size > ARCHIVE_LIMIT:
                        raise BodyTooLarge("备份包超过大小上限")
                    result = await run_in_threadpool(backups.stage, upload.file, inspect=inspect)
                finally:
                    await form.close()
            else:
                with TemporaryFile() as stream:
                    async for chunk in body():
                        await run_in_threadpool(stream.write, chunk)
                    result = await run_in_threadpool(backups.stage, stream, inspect=inspect)
        except BodyTooLarge as exc:
            raise HTTPException(413, str(exc)) from exc
        except (BadZipFile, CompressionError, EOFError, MultiPartException, OSError, RuntimeError, SyntaxError,
                ValueError, sqlite3.Error, Image.DecompressionBombError) as exc:
            raise HTTPException(422, "无效的 Vitals ZIP 备份，或无法写入恢复暂存目录") from exc
        return result if inspect else {"restart_required": True, "message": "备份已校验，重启 Vitals 后恢复生效。"}

    return router
