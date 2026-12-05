import asyncio
from base64 import b64encode
from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import Mock
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
from PIL import Image
from pydantic import SecretStr, ValidationError
import pytest

from backend.agents import AgentRegistry, Heartbeat, require_agent_token
from backend.deck_icons import validate_icon_value
from backend.inventory_models import AppLaunchCommand, AppsSyncCommand, Peripheral
from backend.inventory_windows import Entry, WindowsInventory, start_entries
from backend.native_inventory import NativeInventory, inventory_router


APP = {"id": "a2345678", "name": "Calculator", "running": False}
STAMP = datetime.now(timezone.utc)
DEVICE = {"id": "keyboard-1", "name": "Keyboard", "battery": 60, "charging": False, "source": "bluetooth",
          "kind": "keyboard", "parts": {"case": {"battery": 80, "charging": None}}, "updated_at": STAMP}
AUTH = {"Authorization": "Bearer test-agent-key"}


def png(size=(256,256)):
    out = BytesIO()
    Image.new("RGB", size).save(out, format="PNG")
    return out.getvalue()


def setup(native=None):
    app = FastAPI()
    registry = AgentRegistry()
    inventory = NativeInventory("unknown", registry)
    inventory.native = native
    cfg = Mock(token=SecretStr("test-agent-key"))
    auth = require_agent_token(cfg)
    auth.registry = registry
    registry.legacy_ids.add("mac")
    app.include_router(inventory_router(inventory, auth))
    return app, inventory, registry


def test_evicted_icons_can_be_read_again_and_expired_catalog_releases_space(monkeypatch):
    native = Mock()
    other = {**APP, "id": "b2345678"}
    native.list_apps.return_value = [APP, other]
    native.app_icon.return_value = png()
    monkeypatch.setattr("backend.native_inventory.MAX_CACHE", len(png()))
    _, inventory, _ = setup(native)
    async def scenario():
        for app in (APP, other, APP):
            assert await inventory.icon("hub", app["id"]) == png()
            assert len(inventory.hot_icons) == 1
        assert native.app_icon.call_count == 3
        inventory.snapshots["hub"].deadline = 0
        inventory.expire()
        assert not inventory.snapshots and not inventory.hot_icons and inventory.icon_bytes == 0
    asyncio.run(scenario())


def snapshot(capabilities=("apps", "app_launch", "peripherals")):
    return Heartbeat(os="macos", name="Mac", timestamp=STAMP, capabilities=list(capabilities), peripherals=[DEVICE])


def test_catalog_sort_cache_refresh_icon_and_launch():
    native = Mock()
    native.list_apps.return_value = [{**APP, "id": "a9876543", "name": "Zoom"}, APP]
    native.app_icon.return_value = png()
    native.peripherals.return_value = [DEVICE]
    app, inventory, _ = setup(native)
    with TestClient(app) as client:
        catalog = client.get("/api/apps").json()
        assert [r["name"] for r in catalog["apps"]] == ["Calculator", "Zoom"]
        assert client.get("/api/apps").json() == catalog
        client.get("/api/apps?refresh=1").raise_for_status()
        assert native.list_apps.call_count == 2
        for _ in range(2):
            icon = client.get("/api/apps/icon", params={"id": APP["id"]})
            assert icon.content == png() and icon.headers["cache-control"] == "private, max-age=86400"
            assert client.get("/api/peripherals").json()["devices"][0]["parts"]["case"]["battery"] == 80
        native.app_icon.assert_called_once_with(APP["id"])
        native.peripherals.assert_called_once()
        assert client.get("/api/apps/icon?id=../../file").status_code == 422
        assert client.get("/api/apps/icon?id=unknown0").status_code == 404
        assert asyncio.run(inventory.launch("hub", APP["id"])) == {"ok": True}
        native.launch_app.assert_called_once_with(APP["id"])
        assert client.get("/api/apps?target=missing").status_code == 404
        native.app_icon.side_effect = ValueError
        assert client.get("/api/apps/icon?id=a9876543").status_code == 404


@pytest.mark.parametrize("change", [
    {"battery": 101}, {"battery": "90"}, {"charging": 1}, {"parts": {"unknown": {"battery": 30, "charging": True}}},
    {"id": "../other"}, {"private": True}, {"kind": "unknown"}, {"source": "unknown"}, {"updated_at": "2020-01-01"},
])
def test_peripheral_validates_bounds_and_no_extra_fields(change):
    with pytest.raises(ValidationError):
        Peripheral.model_validate({**DEVICE, **change})


def test_old_agent_defaults_and_strict_commands_and_icon_id():
    assert Heartbeat(name="Mac", os="macos", timestamp=STAMP).peripherals == []
    assert validate_icon_value("app:a2345678") == "app:a2345678"
    for icon in ("app:../abc", "app:ABCDEFGH", "app:abc", "app:"+"a"*65):
        with pytest.raises(ValueError):
            validate_icon_value(icon)
    for cls, payload in [(AppsSyncCommand, {"path": "x"}), (AppLaunchCommand, {"app_id": "../x"}),
                         (AppLaunchCommand, {"app_id": APP["id"], "exe": "injected"})]:
        with pytest.raises(ValidationError):
            cls(payload=payload)


def test_remote_sync_authenticated_delivered_claim_bounded_and_cached(monkeypatch):
    app, inventory, registry = setup()
    registry.heartbeat("mac", snapshot())
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            pending = asyncio.create_task(client.get("/api/apps?target=mac"))
            while "mac" not in inventory.transfers:
                await asyncio.sleep(0)
            cmd = inventory.transfers["mac"].command
            url = f"/api/agents/mac/apps/{cmd}"
            data = {"apps": [APP], "icons": {APP["id"]: b64encode(png()).decode()}}
            assert (await client.post(url, json=data)).status_code == 401
            assert (await client.post(url, headers=AUTH, json=data)).status_code == 404
            assert registry.heartbeat("mac", snapshot())["commands"] == [
                {"id": str(cmd), "action": "apps_sync", "payload": {}, "apps_upload_version": 1},
            ]
            assert (await client.post(f"/api/agents/mac/apps/{uuid4()}", headers=AUTH, json=data)).status_code == 404
            for bad in ({"apps": [APP]*501}, {"apps": [APP,APP]}, {"apps": [APP], "icons": {"aaaaaaaa": ""}},
                        {"apps": [APP], "icons": {APP["id"]: "!!"}},
                        {"apps": [APP], "icons": {APP["id"]: b64encode(png((1,1))).decode()}},
                        {"apps": [APP], "icons": {APP["id"]: "A"*90000}}, {"apps": [APP], "extra": True}):
                assert (await client.post(url, headers=AUTH, json=bad)).status_code == 422
            with monkeypatch.context() as context:
                context.setattr("backend.native_inventory.MAX_UPLOAD", 8)
                assert (await client.post(url, headers=AUTH, json=data)).status_code == 413
            assert (await client.post(url, headers=AUTH, json=data)).status_code == 204
            value = (await pending).json()
            assert value["apps"] == [APP] and (await client.get("/api/apps?target=mac")).json() == value
            assert (await client.post(url, headers=AUTH, json=data)).status_code == 204
            assert (await client.get("/api/apps/icon?target=mac&id=a2345678")).content == png()
            assert (await client.get("/api/peripherals?target=mac")).json()["devices"][0]["battery"] == 60
            assert (await inventory.launch("mac", APP["id"]))["status"] == "queued"
            assert registry.heartbeat("mac", snapshot())["commands"][0]["payload"] == {"app_id": APP["id"]}
            registry.heartbeat("mac", snapshot(capabilities=[]))
            assert (await client.get("/api/apps?target=mac")).status_code == 409
    asyncio.run(scenario())


def test_missing_or_failed_probe_empty_and_unknown_launch():
    app, inv, _ = setup()
    with TestClient(app) as client:
        assert client.get("/api/apps").status_code == 409
        assert client.get("/api/peripherals").json()["devices"] == []
        assert asyncio.run(inv.capabilities()) == []
        with pytest.raises(HTTPException) as err:
            asyncio.run(inv.launch("hub", APP["id"]))
        assert err.value.status_code == 409
        inv.native = Mock()
        inv.native.list_apps.side_effect = OSError
        assert client.get("/api/apps").status_code == 503
        inv.native.list_apps.side_effect = None
        inv.native.list_apps.return_value = [APP]
        with pytest.raises(HTTPException) as err:
            asyncio.run(inv.launch("hub", "missing0"))
        assert err.value.status_code == 404


def test_windows_dedup_caps_focus_and_launch(monkeypatch):
    entries = start_entries({"apps": [{"name": "Editor", "id": "package!Editor"}],
                             "links": [{"name": "Editor", "exe": "x.exe", "link": "menu/editor.lnk"},
                                       {"name": "Other", "exe": "y.exe", "link": "menu/other.lnk"}]})
    assert len(entries) == 2
    editor, other = entries.values()
    assert editor.id == Entry("renamed", "Package!editor").id
    assert editor.target == "menu/editor.lnk"
    shell = WindowsInventory()
    shell.entries = entries
    focus, start = Mock(), Mock()
    monkeypatch.setattr("backend.inventory_windows.visible_windows", lambda: {"package!editor": 201})
    monkeypatch.setattr("backend.inventory_windows.focus", focus)
    monkeypatch.setattr("backend.inventory_windows.os.startfile", start, raising=False)
    shell.launch_app(editor.id)
    focus.assert_called_once_with(201)
    shell.launch_app(other.id)
    start.assert_called_once_with(other.target)
    with pytest.raises(KeyError):
        shell.launch_app("arbitrary-path")
    many = start_entries({"links": [], "apps": [{"name": str(i), "id": str(i)} for i in range(520)]})
    assert len(many) == 500
