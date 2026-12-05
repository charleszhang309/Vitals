from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sqlite3
import stat
from threading import Lock
from types import SimpleNamespace
from zipfile import ZipFile

from fastapi import HTTPException
from PIL import Image
import pytest

from backend.ai_instructions import OVERRIDE_NAME
from backend.backup import Backups
from backend.config import HealthConfig
from backend.deck import DeckStore, MAX_PROFILES, WriteLayout
from backend.deck_plugin_manager import initialize_plugin_tables
from backend.health import HealthStore
from backend.scratchpad import Scratchpad


def fixture_hub(root):
    store = Scratchpad(root)
    store.initialize()
    with store.connect() as db:
        # A legacy schema with no reminder columns or Deck tables.
        db.execute("CREATE TABLE todos(id INTEGER PRIMARY KEY, title TEXT, day TEXT, done INTEGER)")
        db.execute("CREATE TABLE habits(id INTEGER PRIMARY KEY, title TEXT)")
        initialize_plugin_tables(db)
        db.execute("INSERT INTO deck_plugin_management VALUES (1,'fixture-manager-key')")
        db.execute("""INSERT INTO deck_plugin_settings VALUES ('fixture',1,'{"password":"fixture-password"}')""")
    return Backups(store, root, Lock())


def archive_bytes(database, members=None):
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("app.db", database.read_bytes())
        for name, data in (members or {}).items():
            archive.writestr(name, data)
    output.seek(0)
    return output


@pytest.mark.parametrize("at,end", [
    ("0001-01-01T00:00:00+00:00", "0001-01-01T02:00:00+00:00"),
    ("2026-01-01T00:00:00+00:00", "9999-12-31T23:59:59-04:00"),
])
def test_preview_rejects_unusable_sleep_dates(tmp_path, at, end):
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.backup import backup_router
    hub = fixture_hub(tmp_path / "hub")
    HealthStore(hub.store.connect, HealthConfig()).initialize()
    with hub.store.connect() as db:
        db.execute("INSERT INTO health_samples VALUES('sleep_segment',?,?,1,?)", (at, json.dumps({"deep": end}), at))
    app = FastAPI()
    app.include_router(backup_router(hub))
    with TestClient(app) as client:
        response = client.post("/api/system/backup/inspect", content=archive_bytes(hub.store.database).getvalue(),
                               headers={"Content-Type": "application/zip"})
        assert response.status_code == 422 and not hub.pending.exists()


def test_pre_restore_clear_cannot_delete_reused_id(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.scratchpad import scratchpad_router

    hub = fixture_hub(tmp_path / "destination")
    old = hub.store.add_text("old")
    preview = hub.store.clear_preview()
    empty = fixture_hub(tmp_path / "source")
    hub.stage(archive_bytes(empty.store.database))
    with hub.restore_on_startup():
        hub.store.initialize()
    new = hub.store.add_text("new")
    assert new["id"] == old["id"]
    app = FastAPI()
    app.include_router(scratchpad_router(hub.store, 1024))
    with TestClient(app) as client:
        response = client.post("/api/scratchpad/clear", headers={"X-Scratchpad-Generation": preview["generation"]},
                               json=preview["ids"])
        assert response.status_code == 409
        assert client.post("/api/scratchpad/clear", json=preview["ids"]).status_code == 422
        assert [item["text"] for item in hub.store.list_items()] == ["new"]


def test_maintenance_preserves_active_restore_and_keeps_three_recent_upgrade_backups(tmp_path):
    from backend.rate_history import RateHistory

    hub = fixture_hub(tmp_path / "org.vitals.desktop" / "data")
    RateHistory(None, hub.store.connect).initialize()
    hub.work.mkdir(parents=True)
    root = hub.work.parent
    for year in range(2022, 2027):
        (root / f"pre-v3.3.1-{year}0101-120000").mkdir()
    unrelated = root / "pre-v3.3.1-user-backup"
    unrelated.mkdir()
    with hub.store.connect() as db:
        db.executemany("INSERT INTO media_lyrics VALUES(?,?,?)", [("expired","{}",0), ("keep","{}",10**11)])
        db.execute("INSERT INTO rate_snapshots VALUES('USD','CAD',0,1)")
    hub.pending.mkdir()
    hub.maintenance(idle=True)
    assert (root / "pre-v3.3.1-20220101-120000").is_dir()
    hub.pending.rmdir()
    with hub.restore_lock:
        hub.maintenance(idle=True)
    assert (root / "pre-v3.3.1-20220101-120000").is_dir()
    hub.maintenance(idle=True)
    assert sorted(p.name for p in root.glob("pre-v*")) == [
        "pre-v3.3.1-20240101-120000", "pre-v3.3.1-20250101-120000", "pre-v3.3.1-20260101-120000", unrelated.name]
    with hub.store.connect() as db:
        assert [r[0] for r in db.execute("SELECT cache_key FROM media_lyrics")] == ["keep"]
        assert db.execute("SELECT count(*) FROM rate_snapshots").fetchone()[0] == 0


def test_export_copies_only_portable_columns_and_valid_icons(tmp_path):
    backups = fixture_hub(tmp_path / "source")
    HealthStore(backups.store.connect, HealthConfig()).initialize()
    instructions = "自定义说明\r\n".encode("utf-8")
    (backups.data_dir / OVERRIDE_NAME).write_bytes(instructions)
    fingerprint = '{"sleep_minutes":420}'
    received_at = "2026-11-25T10:02:00+00:00"
    with backups.store.connect() as db:
        db.execute("ALTER TABLE habits ADD COLUMN private_setting TEXT")
        db.execute("INSERT INTO habits VALUES(5,'walk','fixture-private-column')")
        db.execute("CREATE TABLE unrelated (value)")
        db.execute("INSERT INTO unrelated VALUES('fixture-unlisted-table')")
        db.execute("""INSERT INTO ai_briefings(date, content, created_at, bark_attempted_at, health_fingerprint)
            VALUES ('2026-11-25', '简报', '2026-11-25T10:00:00Z', '2026-11-25T10:01:00Z', ?)""", (fingerprint,))
        db.execute("INSERT INTO health_sync VALUES (1, ?)", (received_at,))
    image = BytesIO()
    Image.new("RGB", (2, 2)).save(image, format="PNG")
    data = image.getvalue()
    name = sha256(data).hexdigest() + ".png"
    icons = backups.data_dir / "deck_icons"
    icons.mkdir()
    (icons / name).write_bytes(data)
    (icons / ".icon-upload.tmp").write_bytes(b"fixture")
    response = backups.export()
    try:
        with ZipFile(response.path) as archive:
            assert set(archive.namelist()) == {"app.db", "deck_icons/" + name, OVERRIDE_NAME}
            assert archive.read(OVERRIDE_NAME) == instructions
            database = archive.read("app.db")
            assert all(value not in database for value in (
                b"fixture-manager-key", b"fixture-password", b"fixture-private-column", b"fixture-unlisted-table",
            ))
            exported = tmp_path / "exported.db"
            exported.write_bytes(database)
            with closing(sqlite3.connect(exported)) as db:
                assert db.execute("SELECT * FROM habits").fetchall() == [(5, "walk")]
                assert not db.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'deck_plugin_%'").fetchall()
        target = Backups(Scratchpad(tmp_path / "fresh"), tmp_path / "fresh", Lock())
        with Path(response.path).open("rb") as stream:
            target.stage(stream)
        with target.restore_on_startup():
            assert (target.data_dir / "deck_icons" / name).read_bytes() == data
            assert (target.data_dir / OVERRIDE_NAME).read_bytes() == instructions
            with target.store.connect() as db:
                row = db.execute("SELECT bark_attempted_at, health_fingerprint FROM ai_briefings").fetchone()
                assert tuple(row) == ("2026-11-25T10:01:00Z", fingerprint)
                assert db.execute("SELECT received_at FROM health_sync").fetchone()[0] == received_at
                initialize_plugin_tables(db)
                assert not db.execute("SELECT * FROM deck_plugin_management").fetchall()
    finally:
        response.directory.cleanup()


def test_legacy_restore_preserves_destination_plugin_state_at_restart(tmp_path):
    from backend.calendar_sources import initialize_create_targets
    source = fixture_hub(tmp_path / "source")
    target = fixture_hub(tmp_path / "destination")
    source.store.add_text("legacy note")
    code = target.data_dir / "plugins" / "fixture" / "plugin.py"
    code.parent.mkdir(parents=True)
    code.write_bytes(b"# synthetic local plugin")
    target.stage(archive_bytes(source.store.database))
    with target.store.connect() as db:
        initialize_create_targets(db)
        db.execute("INSERT INTO calendar_create_targets VALUES('apple','pending-create','home')")
        db.execute("UPDATE deck_plugin_management SET key='destination-key'")
        db.execute("""UPDATE deck_plugin_settings SET enabled=0,settings='{"password":"destination-only"}'""")
    with target.restore_on_startup():
        assert code.read_bytes() == b"# synthetic local plugin"
        assert target.store.list_items()[0]["text"] == "legacy note"
        with target.store.connect() as db:
            assert db.execute("SELECT child FROM calendar_create_targets WHERE operation='pending-create'").fetchone()[0] == "home"
            assert db.execute("SELECT key FROM deck_plugin_management").fetchone()[0] == "destination-key"
            assert tuple(db.execute("SELECT enabled,settings FROM deck_plugin_settings").fetchone()) == (
                0, '{"password":"destination-only"}',
            )


@pytest.mark.parametrize("legacy", [True, False])
def test_restore_preserves_profiles_and_advances_global_revision(tmp_path, legacy):
    source = fixture_hub(tmp_path / "source")
    deck = DeckStore(source.store.connect)
    deck.initialize()
    layout = deck.read()["layout"]
    layout.scenes[0].title = "Main display"
    layout.auto_switch = False
    layout.scenes[0].auto_apps = ["code.exe", "com.microsoft.VSCode"]
    deck.write(WriteLayout(revision=0, layout=layout))
    target = fixture_hub(tmp_path / "target")
    live = DeckStore(target.store.connect)
    live.initialize()
    with target.store.connect() as db:
        db.execute("UPDATE deck_layout SET revision=?", (12 if legacy else 1,))
    if legacy:
        with source.store.connect() as db:
            db.execute("DROP TABLE deck_profiles")
        target.stage(archive_bytes(source.store.database))
    else:
        layout.scenes[0].title = "Laptop"
        deck.write(WriteLayout(revision=1, layout=layout), "mac")
        with source.store.connect() as db:
            db.execute("UPDATE deck_layout SET document='stale mirror' WHERE id=1")
        response = source.export()
        try:
            with Path(response.path).open("rb") as stream:
                target.stage(stream)
        finally:
            response.directory.cleanup()
    with target.restore_on_startup():
        restored = DeckStore(target.store.connect)
        assert restored.read()["layout"].scenes[0].title == "Main display"
        view = restored.read("mac")
        assert view["layout"].auto_switch is False
        assert view["layout"].scenes[0].auto_apps == ["code.exe", "com.microsoft.VSCode"]
        assert view["revision"] == (13 if legacy else 3)
        assert view["profiles"] == (["hub"] if legacy else ["hub", "mac"])
        assert view["source"] == ("hub" if legacy else "mac")
        assert view["layout"].scenes[0].title == ("Main display" if legacy else "Laptop")
        with target.store.connect() as db:
            assert db.execute("""SELECT l.document=p.document FROM deck_layout l CROSS JOIN deck_profiles p
                                 WHERE l.id=1 AND p.device_id='hub'""").fetchone()[0]


@pytest.mark.parametrize("revision", [2**53 - 3, 2**53 - 2, 2**53 - 1, 2**63 - 1])
def test_ceiling_restore_can_be_exported_and_restored_again(tmp_path, revision):
    hub = fixture_hub(tmp_path / "hub")
    DeckStore(hub.store.connect).initialize()
    with hub.store.connect() as db:
        db.execute("UPDATE deck_layout SET revision=?", (revision,))
    hub.stage(archive_bytes(hub.store.database))
    with hub.restore_on_startup():
        restored = DeckStore(hub.store.connect).read()["revision"]
        assert 0 < restored < 2**53 - 1 and restored != revision
    response = hub.export()
    try:
        with hub.store.connect() as db:
            db.execute("UPDATE deck_layout SET revision=?", (2**53 - 1,))
        with Path(response.path).open("rb") as stream:
            hub.stage(stream)
        with hub.restore_on_startup():
            view = DeckStore(hub.store.connect).read()
            assert 0 < view["revision"] < 2**53 - 1
            DeckStore(hub.store.connect).write(WriteLayout(revision=view["revision"], layout=view["layout"]))
    finally:
        response.directory.cleanup()


def test_restore_invalidates_equal_staged_revision_at_rollover(tmp_path):
    hub = fixture_hub(tmp_path / "hub")
    deck = DeckStore(hub.store.connect)
    deck.initialize()
    with hub.store.connect() as db:
        db.execute("UPDATE deck_layout SET revision=?", (2**53 - 3,))
    hub.stage(archive_bytes(hub.store.database))
    with hub.store.connect() as db:
        db.execute("UPDATE deck_layout SET revision=?", (2**53 - 2,))
    with hub.restore_on_startup():
        assert deck.read()["revision"] == 1


@pytest.mark.parametrize("profile", ["hub", "second"])
def test_restore_rejects_invalid_stored_layout(tmp_path, profile):
    hub = fixture_hub(tmp_path / "hub")
    DeckStore(hub.store.connect).initialize()
    with hub.store.connect() as db:
        db.execute("INSERT OR REPLACE INTO deck_profiles VALUES (?, ?)", (profile, '{"scenes":[]}'))
    with pytest.raises(ValueError, match="Deck 场景配置无效"):
        hub.stage(archive_bytes(hub.store.database))
    assert not hub.pending.exists()


@pytest.mark.parametrize("limit", ["count", "bytes"])
def test_restore_enforces_profile_limits(tmp_path, limit):
    source = fixture_hub(tmp_path / "source")
    deck = DeckStore(source.store.connect)
    deck.initialize()
    with source.store.connect() as db:
        if limit == "count":
            db.executemany("INSERT INTO deck_profiles SELECT ?, document FROM deck_layout",
                           [(f"agent-{i}",) for i in range(MAX_PROFILES)])
        else:
            db.execute("UPDATE deck_profiles SET document=?", ("界" * 90000,))
    with pytest.raises(ValueError, match="Deck 布局超过大小限制"):
        source.stage(archive_bytes(source.store.database))


@pytest.mark.parametrize("kind,key", [("text", "a" * 32), ("file", "../outside"), ("file", None), ("unknown", None)])
def test_restore_checks_every_scratchpad_record(tmp_path, kind, key):
    hub = fixture_hub(tmp_path / "data")
    with hub.store.connect() as db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute("INSERT INTO scratchpad(kind,storage_key,size_bytes,created_at) VALUES(?,?,0,'now')", (kind, key))
    with pytest.raises(ValueError):
        hub.stage(archive_bytes(hub.store.database))
    assert not hub.pending.exists()


@pytest.mark.parametrize("name,data", [
    ("deck_icons/" + "a" * 64 + ".svg", b"<svg/>"),
    ("deck_icons/" + sha256(b"<html/>").hexdigest() + ".svg", b"<html/>"),
    ("deck_icons/icon.svg", b"<svg/>"),
    ("plugins/fixture/plugin.py", b"# package"),
])
def test_invalid_archive_members_never_stage(tmp_path, name, data):
    hub = fixture_hub(tmp_path / "data")
    with pytest.raises(ValueError):
        hub.stage(archive_bytes(hub.store.database, {name: data}))
    assert not hub.pending.exists()


def test_invalid_attachment_paths_never_read_or_delete(tmp_path, monkeypatch):
    hub = fixture_hub(tmp_path / "data")
    item = hub.store.add_file(BytesIO(b"item"), "file", 4, "text/plain")["id"]
    outside = hub.data_dir / "outside"
    outside.write_bytes(b"keep")
    with hub.store.connect() as db:
        key = db.execute("SELECT storage_key FROM scratchpad WHERE id=?", (item,)).fetchone()[0]
        db.execute("UPDATE scratchpad SET storage_key='../outside' WHERE id=?", (item,))
    for action in (hub.store.open_file, hub.store.delete):
        with pytest.raises(HTTPException) as error:
            action(item)
        assert error.value.status_code == 409
    assert outside.read_bytes() == b"keep"

    with hub.store.connect() as db:
        db.execute("UPDATE scratchpad SET storage_key=? WHERE id=?", (key, item))
    original = Path.lstat
    for flagged in (hub.store.uploads, hub.store.uploads / key):
        def reparse(path):
            status = original(path)
            if path == flagged:
                return SimpleNamespace(st_mode=status.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return status

        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", reparse)
            for action in (hub.store.open_file, hub.store.delete):
                with pytest.raises(HTTPException):
                    action(item)


@pytest.mark.parametrize("interrupted_after", ["journal", "backup", "promotion", "merge"])
def test_restart_finishes_local_merge_before_migrations(tmp_path, interrupted_after):
    import json
    from uuid import uuid4
    from backend.agents import AgentRegistry, EnrollmentRequest
    from backend.backup_database import retain_local_plugin_settings
    hub = fixture_hub(tmp_path / "destination")
    HealthStore(hub.store.connect, HealthConfig()).initialize()
    hub.stage(archive_bytes(hub.store.database))
    agents = AgentRegistry(hub.store.connect)
    agents.restore_profiles()
    agents.enroll("retired", EnrollmentRequest(kind="agent", name="Retired"))
    agents.revoke("retired")
    with hub.store.connect() as db:
        db.execute("INSERT INTO health_export_targets VALUES('export', 'original-directory')")
    restore_id = "20261204-" + uuid4().hex
    previous = hub.work / f"previous-{restore_id}"
    journal = hub.work / "restore-phase"
    journal.write_text(json.dumps([restore_id, True, "install"]), encoding="ascii")
    if interrupted_after != "journal":
        hub.data_dir.rename(previous)
    if interrupted_after in {"promotion", "merge"}:
        hub.pending.rename(hub.data_dir)
    if interrupted_after == "merge":
        retain_local_plugin_settings(previous / "app.db", hub.store.database)
    restarted = Backups(hub.store, hub.data_dir, Lock())
    with restarted.restore_on_startup():
        with hub.store.connect() as db:
            assert tuple(db.execute("SELECT device_kind,device_token_hash FROM agent_profiles WHERE device_id='retired'").fetchone()) == ("agent", None)
            assert tuple(db.execute("SELECT * FROM health_export_targets").fetchone()) == ("export", "original-directory")
    assert not journal.exists()


def test_locked_promotion_can_retry_after_restart(tmp_path, monkeypatch):
    import backend.backup as module
    hub = fixture_hub(tmp_path / "hub")
    hub.store.add_text("snapshot")
    hub.stage(archive_bytes(hub.store.database))
    hub.store.add_text("destination only")
    rename = module.move_restore_directory
    def locked(source, destination):
        if source == hub.pending:
            raise PermissionError("busy")
        rename(source, destination)
    with monkeypatch.context() as patch:
        patch.setattr(module, "move_restore_directory", locked)
        with pytest.raises(PermissionError), hub.restore_on_startup():
            pytest.fail("served before migration")
    assert len(hub.store.list_items()) == 2 and hub.pending.is_dir()
    with hub.restore_on_startup():
        assert [row["text"] for row in hub.store.list_items()] == ["snapshot"]
