from datetime import datetime, timedelta, timezone
import ctypes
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
from uuid import uuid4
from zoneinfo import ZoneInfo
import subprocess
import sys

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from backend.tests.hostauth import HOST_DENIAL, host_client
from backend.config import ROOT, Settings, load_settings
from backend import controls_windows, health
from backend.health import HealthStore
from backend.life import LifeStore
from backend.main import HubLogFormatter, create_app, desktop_access_errors
from backend.native_inventory import NativeInventory
from backend.scratchpad import Scratchpad


def local_client(tmp_path, settings, config_path):
    app = create_app(settings, tmp_path / "store", static_dir=tmp_path / "static", config_path=config_path)
    return host_client(app)


def test_health_import_setup_keeps_token_private_and_checks_paths(tmp_path):
    path = tmp_path / "fixture.json"
    folder = tmp_path / "exports"
    folder.mkdir()
    client = local_client(tmp_path, Settings(), path)
    endpoint = "/api/setup/config"
    base = client.get(endpoint).json()
    for invalid in ("relative", str(folder / ".."), "//server/share", "\\\\?\\C:\\exports", str(folder / "missing")):
        assert client.patch(endpoint, json={"health": {"export_dir": invalid}}).status_code == 422
    response = client.patch(endpoint, json={"revision": base["revision"], "health": {
        "export_dir": str(folder), "ingest_token_action": "generate",
    }})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    saved = response.json()
    token = saved["ingest_token"]
    assert len(token) >= 40 and saved["restart_required"]
    assert saved["health"]["has_ingest_token"]
    reread = client.get(endpoint)
    assert token not in reread.text and "ingest_token" not in reread.json()
    stale = client.patch(endpoint, json={"revision": base["revision"], "health": {"ingest_token_action": "clear"}})
    assert stale.status_code == 409 and stale.json()["code"] == "config_changed"
    cleared = client.patch(endpoint, json={"revision": saved["revision"], "health": {
        "export_dir": None, "ingest_token_action": "clear",
    }}).json()
    assert cleared["health"] == {"timezone": "UTC", "export_dir": None, "has_ingest_token": False}
    assert load_settings(path).health.export_dir_real is None
    assert not cleared["restart_required"]
    protected = client.get("/api/setup/health/imports", headers={"X-Forwarded-For": "100.64.0.5"})
    assert protected.status_code == 403 and protected.json() == HOST_DENIAL


def test_import_results_are_bounded_safe_and_keep_last_success(tmp_path, monkeypatch):
    folder = tmp_path / "exports"
    folder.mkdir()
    (folder / "steps.json").write_text(json.dumps({"data": {"metrics": [
        {"name": "step_count", "data": [{"date": "2026-11-25 08:00:00 -0500", "qty": 100}]}
    ]}}), encoding="utf-8")
    settings = Settings(health={"export_dir": folder})
    client = local_client(tmp_path, settings, tmp_path / "fixture.json")
    scratch = Scratchpad(tmp_path / "store")
    scratch.initialize()
    store = HealthStore(scratch.connect, settings.health)
    store.initialize()
    store.scan()
    for index in range(21):
        (folder / f"broken-{index}.json").write_text("{", encoding="utf-8")
    store.scan()
    status = store.import_status()
    assert len(status["items"]) == 20 and status["last_success_at"]
    assert all(row["status"] == "failed" and row["reason"] == "invalid" for row in status["items"])
    assert all("/" not in row["file"] and "\\" not in row["file"] for row in status["items"])
    monkeypatch.setattr(HealthStore, "import_status", lambda _: status)
    result = client.get("/api/setup/health/imports")
    assert result.headers["cache-control"] == "no-store" and result.json() == status


def test_deck_lists_and_windows_peripheral_options_apply_live(tmp_path, monkeypatch):
    async def allowed(*_):
        return None

    monkeypatch.setattr("backend.setup_api.destination_warning", allowed)
    path = tmp_path / "fixture.json"
    client = local_client(tmp_path, Settings(), path)
    client.app.state.host_platform = "windows"
    seen = []
    monkeypatch.setattr(NativeInventory, "set_peripheral_options", lambda _, *options: seen.append(options))
    endpoint = "/api/setup/config"
    base = client.get(endpoint).json()
    folder = {"id": "projects", "name": "Projects", "path": str(tmp_path)}
    webhook = {"id": "build", "name": "Build", "method": "POST", "url": "https://example.test/fixture-secret"}
    result = client.patch(endpoint, json={"revision": base["revision"], "deck": {"folders": [folder], "webhooks": [webhook]},
                                         "peripherals_vendor_hid": False, "peripherals_include_phones": True})
    assert result.status_code == 200 and not result.json()["restart_required"]
    assert seen == [(False, True)]
    assert "fixture-secret" not in result.text
    assert result.json()["deck"]["webhooks"] == [
        {"id": "build", "name": "Build", "method": "POST", "url_configured": True, "allow_local": False},
    ]
    assert client.get("/api/deck/catalog").json()["folders"] == [{"id": "projects", "name": "Projects"}]
    del webhook["url"]
    webhook["method"] = "GET"
    keep = client.patch(endpoint, json={"deck": {"webhooks": [webhook]}}).json()
    assert keep["deck"]["webhooks"][0]["url_configured"]
    stale = client.patch(endpoint, json={"revision": base["revision"], "deck": {"webhooks": []}})
    assert stale.status_code == 409
    webhook["url"] = None
    assert not client.patch(endpoint, json={"deck": {"webhooks": [webhook]}}).json()["deck"]["webhooks"][0]["url_configured"]
    assert client.get("/api/deck/catalog").json()["webhooks"] == []
    client.app.state.host_platform = "macos"
    assert client.patch(endpoint, json={"peripherals_include_phones": False}).status_code == 422


def test_missing_saved_deck_folder_can_load_be_renamed_and_removed(tmp_path):
    path = tmp_path / "fixture.json"
    folder = tmp_path / "removable"
    folder.mkdir()
    client = local_client(tmp_path, Settings(), path)
    endpoint = "/api/setup/config"
    entry = {"id": "projects", "name": "Projects", "path": str(folder)}
    assert client.patch(endpoint, json={"deck": {"folders": [entry]}}).status_code == 200
    folder.rmdir()
    assert load_settings(path).deck.folders[0].path == str(folder)
    saved = client.get(endpoint).json()
    assert saved["deck"]["folders"] == [entry | {"available": False}]
    renamed = client.patch(endpoint, json={"revision": saved["revision"], "deck": {"folders": [entry | {"name": "Work"}]}})
    assert renamed.status_code == 200
    assert client.patch(endpoint, json={"deck": {"folders": [entry | {"path": str(folder / "other")}]}}).status_code == 422
    assert client.patch(endpoint, json={"deck": {"folders": []}}).status_code == 200
    with pytest.raises(HTTPException) as caught:
        controls_windows.open_folder("custom:projects", {"projects": str(folder)})
    assert caught.value.detail == "文件夹不可用"


def test_setup_warns_about_a_blocked_webhook_without_exposing_its_url(tmp_path):
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps({"deck": {"webhooks": [
        {"id": "hook", "name": "Hook", "url": "http://127.0.0.1/private-path"},
    ]}}), encoding="utf-8")
    client = local_client(tmp_path, Settings(), path)
    result = client.get("/api/setup/config")
    assert "private-path" not in result.text
    row = result.json()["deck"]["webhooks"][0]
    assert row["destination_warning"] == "Deck Webhook 无法访问本机或局域网地址"
    updated = client.patch("/api/setup/config", json={"revision": result.json()["revision"], "deck": {"webhooks": [
        {"id": "hook", "name": "Hook", "allow_local": True},
    ]}}).json()["deck"]["webhooks"][0]
    assert updated["allow_local"] and updated["url_configured"] and "destination_warning" not in updated


def link_directory(link, target):
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_health_scan_skips_replaced_export_root(tmp_path):
    folder = tmp_path / "exports"
    folder.mkdir()
    scratch = Scratchpad(tmp_path / "store")
    scratch.initialize()
    store = HealthStore(scratch.connect, Settings(health={"export_dir": folder}).health)
    store.initialize()
    store.scan()
    folder.rmdir()
    replacement = tmp_path / "elsewhere"
    replacement.mkdir()
    (replacement / "unapproved.json").write_text("{", encoding="utf-8")
    link_directory(folder, replacement)
    store.scan()
    items = store.import_status()["items"]
    assert [(row["file"], row["status"], row["reason"]) for row in items] == [("exports", "skipped", "redirected")]


def test_health_save_pins_export_path_across_restarts(tmp_path):
    target = tmp_path / "private" / "var"
    (target / "exports").mkdir(parents=True)
    parent = tmp_path / "var"
    link_directory(parent, target)
    folder = parent / "exports"
    config_path = tmp_path / "fixture.json"
    client = local_client(tmp_path, Settings(), config_path)
    endpoint = "/api/setup/config"
    root_link = parent / "linked"
    link_directory(root_link, target / "exports")
    assert client.patch(endpoint, json={"health": {"export_dir": str(root_link)}}).status_code == 422
    assert client.patch(endpoint, json={"health": {"export_dir": str(folder)}}).status_code == 200
    saved = load_settings(config_path).health
    assert saved.export_dir == folder and str(saved.export_dir_real) == str(folder.resolve())
    (folder / "steps.json").write_text(json.dumps({"data": {"metrics": [
        {"name": "step_count", "data": [{"date": "2026-11-25 08:00:00 -0500", "qty": 550}]}
    ]}}), encoding="utf-8")
    scratch = Scratchpad(tmp_path / "store")
    scratch.initialize()
    store = HealthStore(scratch.connect, saved)
    store.initialize()
    store.scan()
    assert [(row["file"], row["status"]) for row in store.import_status()["items"]] == [("steps.json", "imported")]

    other = tmp_path / "other"
    (other / "exports").mkdir(parents=True)
    (other / "exports" / "elsewhere.json").write_text("{", encoding="utf-8")
    if sys.platform == "win32":
        parent.rmdir()
    else:
        parent.unlink()
    link_directory(parent, other)
    store = HealthStore(scratch.connect, load_settings(config_path).health)
    store.initialize()
    store.scan()
    assert [(row["file"], row["reason"]) for row in store.import_status()["items"]] == [("exports", "redirected")]


def test_health_legacy_pin_survives_restart_and_resave(tmp_path):
    parent = tmp_path / "alias"
    first, second = tmp_path / "first", tmp_path / "second"
    for target, steps in ((first, 550), (second, 700)):
        exports = target / "exports"
        exports.mkdir(parents=True)
        (exports / "steps.json").write_text(json.dumps({"data": {"metrics": [
            {"name": "step_count", "data": [{"date": "2026-11-25 08:00:00 -0500", "qty": steps}]}
        ]}}), encoding="utf-8")
    link_directory(parent, first)
    folder = parent / "exports"
    config_path = tmp_path / "fixture.json"
    config_path.write_text(json.dumps({"health": {"export_dir": str(folder)}}), encoding="utf-8")
    scratch = Scratchpad(tmp_path / "store")
    scratch.initialize()

    def restart_and_scan():
        store = HealthStore(scratch.connect, load_settings(config_path).health)
        store.initialize()
        store.scan()
        return [(row["file"], row["status"], row["reason"]) for row in store.import_status()["items"]]

    assert restart_and_scan() == [("steps.json", "imported", None)]
    if sys.platform == "win32":
        parent.rmdir()
    else:
        parent.unlink()
    link_directory(parent, second)
    assert restart_and_scan() == [("exports", "skipped", "redirected")]

    client = local_client(tmp_path, load_settings(config_path), config_path)
    response = client.patch("/api/setup/config", json={"health": {"export_dir": str(folder)}})
    assert response.status_code == 200 and response.json()["restart_required"]
    assert restart_and_scan() == [("steps.json", "imported", None)]


def test_health_rejects_case_only_export_redirect_until_resaved(tmp_path, monkeypatch):
    folder = tmp_path / "alias" / "exports"
    first = PureWindowsPath(r"C:\Local\Exports")
    second = PureWindowsPath(r"C:\Local\exports")
    assert first == second and str(first) != str(second)
    config_path = tmp_path / "fixture.json"
    config_path.write_text(json.dumps({"health": {"export_dir": str(folder), "export_dir_real": str(first)}}),
                           encoding="utf-8")
    settings = load_settings(config_path)
    scratch = Scratchpad(tmp_path / "store")
    scratch.initialize()
    monkeypatch.setattr(health, "resolve_export_dir", lambda _: second)
    store = HealthStore(scratch.connect, settings.health)
    store.initialize()
    store.scan()
    assert [(row["status"], row["reason"]) for row in store.import_status()["items"]] == [("skipped", "redirected")]

    monkeypatch.setattr("backend.setup_api.resolve_export_dir", lambda _: second)
    client = local_client(tmp_path, settings, config_path)
    response = client.patch("/api/setup/config", json={"health": {"export_dir": str(folder)}})
    assert response.status_code == 200 and response.json()["restart_required"]
    assert str(load_settings(config_path).health.export_dir_real) == str(second)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junction resolution")
@pytest.mark.parametrize("destination", [
    r"\\server\share\elsewhere", r"\??\UNC\server\share", r"\\.\C:\elsewhere",
    r"\\?\GLOBALROOT\Device\HarddiskVolume1", r"\\?\Z:\elsewhere",
])
def test_health_checks_windows_redirect_destination_before_traversing(tmp_path, monkeypatch, destination):
    target = tmp_path / "target"
    target.mkdir()
    parent = tmp_path / "alias"
    link_directory(parent, target)
    nested = target / "nested"
    link_directory(nested, tmp_path)
    lstat, readlink = Path.lstat, os.readlink
    drive_type = ctypes.windll.kernel32.GetDriveTypeW

    def checked_lstat(path):
        assert path.name not in {"exports", "elsewhere"}, f"traversed unapproved path {path}"
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", checked_lstat)
    monkeypatch.setattr(os, "readlink", lambda path: destination if path == nested else readlink(path))
    monkeypatch.setattr(ctypes.windll.kernel32, "GetDriveTypeW",
                        lambda root: 4 if root.value == "Z:\\" else drive_type(root))
    with pytest.raises(ValueError):
        health.resolve_export_dir(parent / "nested" / "exports")


def test_startup_failure_exits_through_timestamped_logger(tmp_path):
    path = tmp_path / "invalid.json"
    path.write_text("{", encoding="utf-8")
    result = subprocess.run([sys.executable, "-m", "backend.main", "--config", str(path),
                             "--data-dir", str(tmp_path / "unused")],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert result.returncode == 1
    assert re.search(r"^\d{4}-\d\d-\d\dT\S+ ERROR backend\.main:", result.stderr, re.MULTILINE)
    assert "ValidationError" in result.stderr
    assert not (tmp_path / "unused").exists()


def test_todos_receives_reminders_status_and_focus_preserves_start(tmp_path):
    settings = Settings(agents={"token": "fixture-token"})
    app = create_app(settings, tmp_path / "store", static_dir=tmp_path / "static")
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))
    scratch = Scratchpad(tmp_path / "store")
    scratch.initialize()
    LifeStore(scratch.connect, ZoneInfo("UTC")).initialize()
    assert "reminders" not in client.get("/api/todos").json()
    now = datetime.now(timezone.utc)
    status = {"list_name": "Work", "last_success_at": now.isoformat(), "last_error": "apple", "item_count": 3}
    enrolled = client.post("/api/agents/mac/enroll", headers={"Authorization": "Bearer fixture-token"},
                           json={"kind": "agent", "name": "Mac"})
    bearer = {"Authorization": "Bearer " + enrolled.raise_for_status().json()["device_token"]}
    response = client.post("/api/agents/mac/heartbeat", headers=bearer, json={
        "os": "macos", "name": "Mac", "timestamp": now.isoformat(), "reminders": {**status, "title": "private"},
    })
    assert response.status_code == 200
    reported = client.get("/api/todos").json()["reminders"]
    assert {key: reported[key] for key in ("list_name", "last_error", "item_count")} == {
        "list_name": "Work", "last_error": "apple", "item_count": 3,
    }
    assert datetime.fromisoformat(reported["last_success_at"]) == now and "title" not in reported
    assert "reminders" not in client.get("/api/habits").json()

    session = str(uuid4())
    started = (now - timedelta(minutes=35)).isoformat()
    payload = {"session_id": session, "duration_minutes": 25, "completed_at": now.isoformat(), "started_at": started}
    assert client.post("/api/focus", json=payload).json()["items"][0]["started_at"] == started
    assert client.patch(f"/api/focus/{session}", json={"duration_minutes": 20}).status_code == 204
    focus = client.get("/api/focus").json()
    assert focus["total_minutes"] == 20 and focus["items"][0]["started_at"] == started
    assert client.delete(f"/api/focus/{session}").status_code == 204


def test_hub_logs_prefix_every_line_and_keep_access_filter():
    logger = logging.LogRecord("backend.fixture", logging.INFO, "", 1, "one\ntwo", (), None)
    formatted = HubLogFormatter().format(logger).splitlines()
    assert len(formatted) == 2
    assert all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d INFO backend\.fixture: (one|two)", line)
               for line in formatted)
    args = ("peer", "GET", "/a?private=1", "1.1", 404)
    access = logging.LogRecord("uvicorn.access", logging.INFO, "", 1, "%s %s %s %s %s", args, None)
    assert desktop_access_errors(access)
    assert "private" not in HubLogFormatter().format(access)
    access.args = (*args[:-1], 200)
    assert not desktop_access_errors(access)
