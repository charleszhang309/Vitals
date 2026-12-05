import asyncio
import base64
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest

from backend.agents import AgentRegistry, CommandResult, Heartbeat, agents_router, require_agent_token
from backend.config import Settings
from backend.deck import Action, Layout, deck_router
from backend.deck_actions import DeckActions
from backend.native_inventory import NativeInventory, inventory_router
from mac_agent import native_inventory as mac
from mac_agent.agent import process_commands


APP_ID = sha256(b"org.example.app").hexdigest()
TOKEN = "my-test-agent-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def icon_png():
    with BytesIO() as data:
        Image.new("RGBA", (256, 256), "red").save(data, "PNG")
        return data.getvalue()


def connection(inventory):
    app = FastAPI()
    settings = Settings(agents={"token": TOKEN})
    auth = require_agent_token(settings.agents)
    auth.registry = inventory.agents
    auth.registry.legacy_ids.add("mac")
    app.include_router(inventory_router(inventory, auth))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://vitals.test")


def heartbeat(*capabilities):
    return Heartbeat(name="test", os="macos", timestamp=datetime.now(timezone.utc), capabilities=list(capabilities))


async def next_command(registry, target, snapshot):
    for _ in range(100):
        await asyncio.sleep(0.005)
        response = registry.heartbeat(target, snapshot)
        if response["commands"]:
            return response["commands"][0]
    pytest.fail("No command reached the agent")


def test_mac_hub_lists_and_launches_by_opaque_id(tmp_path, monkeypatch):
    app = mac.InstalledApp(APP_ID, "Demo", True, "org.example.app", tmp_path / "Demo.app")
    scan = Mock(return_value=(app,))
    monkeypatch.setattr(mac, "scan_apps", scan)
    monkeypatch.setattr(mac, "render_app_icon", lambda _: icon_png())
    native = Mock()
    monkeypatch.setattr(mac, "native", native)
    registry = AgentRegistry()
    inventory = NativeInventory("macos", registry)
    deck = DeckActions(Settings(), None, "macos", registry, None, None, None, inventory)

    async def exercise():
        async with connection(inventory) as client:
            initial = await client.get("/api/apps")
            cached = await client.get("/api/apps")
            refreshed = await client.get("/api/apps", params={"refresh": True})
            assert initial.status_code == 200
            assert cached.json() == initial.json()
            assert refreshed.json()["apps"] == [{"id": APP_ID, "name": "Demo", "running": True,
                                                 "foreground_id": "org.example.app"}]
            assert datetime.fromisoformat(refreshed.json()["refreshed_at"]).utcoffset() is not None
            assert scan.call_count == 2
            icon = await client.get("/api/apps/icon", params={"id": APP_ID})
            assert icon.headers["content-type"] == "image/png"
            assert icon.content == icon_png()
        assert await deck.invoke(Action(id="app", params={"app_id": APP_ID}), "hub", None) == {}
        with pytest.raises(HTTPException) as exc:
            await deck.invoke(Action(id="app", params={"app_id": "unlisted"}), "hub", None)
        assert exc.value.status_code == 404

    asyncio.run(exercise())
    native.assert_called_once_with("/usr/bin/open", "-b", "org.example.app")


def test_remote_inventory_checks_token_delivery_identity_and_valid_png():
    registry = AgentRegistry()
    device = heartbeat("apps")
    registry.heartbeat("mac", device)
    inventory = NativeInventory("linux", registry)
    payload = {"apps": [{"id": APP_ID, "name": "Demo", "running": False}],
               "icons": {APP_ID: base64.b64encode(icon_png()).decode("ascii")}}

    async def exercise():
        async with connection(inventory) as client:
            requests = [asyncio.create_task(client.get("/api/apps", params={"target": "mac"})) for _ in range(2)]
            command = await next_command(registry, "mac", device)
            assert command == {"id": command["id"], "action": "apps_sync", "payload": {}, "apps_upload_version": 1}
            upload = f"/api/agents/mac/apps/{command['id']}"
            assert (await client.post(upload, json=payload)).status_code == 401
            wrong_device = upload.replace("/mac/", "/other/")
            assert (await client.post(wrong_device, headers=HEADERS, json=payload)).status_code == 401
            invalid = {**payload, "icons": {APP_ID: base64.b64encode(b"not png").decode("ascii")}}
            assert (await client.post(upload, headers=HEADERS, json=invalid)).status_code == 422
            assert (await client.post(upload, headers=HEADERS, json=payload)).status_code == 204
            registry.result("mac", UUID(command["id"]), CommandResult(ok=True))
            for response in await asyncio.gather(*requests):
                assert response.status_code == 200
                assert response.json()["apps"] == payload["apps"]
            icon = await client.get("/api/apps/icon", params={"id": APP_ID, "target": "mac"})
            assert icon.content == icon_png()
            assert (await client.post(upload, headers=HEADERS, json=payload)).status_code == 204
            assert (await client.get("/api/apps")).status_code == 409
            assert (await client.get("/api/apps/icon", params={"id": APP_ID})).status_code == 409

    asyncio.run(exercise())


def test_remote_catalog_and_refresh_complete_before_background_icons_arrive():
    registry = AgentRegistry()
    device = heartbeat("apps")
    registry.heartbeat("mac", device)
    inventory = NativeInventory("linux", registry)
    app = {"id": APP_ID, "name": "Demo", "running": False, "foreground_id": "org.example.demo"}
    payload = {"apps": [app], "icons": {APP_ID: base64.b64encode(icon_png()).decode("ascii")}}

    async def exercise():
        async with connection(inventory) as client:
            async def list_before_icons(refresh=False):
                request = asyncio.create_task(client.get("/api/apps", params={"target": "mac", "refresh": str(refresh)}))
                command = await next_command(registry, "mac", device)
                upload = f"/api/agents/mac/apps/{command['id']}"
                reply = await client.post(upload, params={"phase": "apps"}, headers=HEADERS, json={"apps": [app]})
                assert reply.status_code == 204
                registry.result("mac", UUID(command["id"]), CommandResult(ok=True))
                catalog = (await asyncio.wait_for(request, 1)).json()
                assert catalog["apps"] == [app] and catalog["icon_status"] == "pending"
                return upload, {"target": "mac", "revision": catalog["revision"]}

            old, old_revision = await list_before_icons()
            old_ready = asyncio.create_task(client.get("/api/apps/icons-ready", params=old_revision))
            upload, revision = await list_before_icons(refresh=True)
            assert (await asyncio.wait_for(old_ready, 1)).json() == {"status": "superseded"}
            assert revision != old_revision
            params = {"phase": "icons"}
            assert (await client.post(old, params=params, headers=HEADERS, json=payload)).status_code == 404
            assert (await client.post(upload, params=params, json=payload)).status_code == 401
            icon_query = {**revision, "id": APP_ID}
            assert (await asyncio.wait_for(client.get("/api/apps/icon", params=icon_query), 1)).status_code == 404
            ready = asyncio.create_task(client.get("/api/apps/icons-ready", params=revision))
            await asyncio.sleep(0)
            assert not ready.done()
            assert (await client.post(upload, params=params, headers=HEADERS, json=payload)).status_code == 204
            assert (await asyncio.wait_for(ready, 1)).json() == {"status": "ready"}
            assert (await client.get("/api/apps/icon", params=icon_query)).content == icon_png()
            assert (await client.get("/api/apps/icon", params={**old_revision, "id": APP_ID})).status_code == 404
            assert (await client.post(upload, params=params, headers=HEADERS, json=payload)).status_code == 404

    asyncio.run(exercise())


@pytest.mark.parametrize("phase", ["apps", "icons"])
def test_inventory_upload_failure_releases_catalog_or_icon_wait(phase):
    registry = AgentRegistry()
    device = heartbeat("apps")
    registry.heartbeat("mac", device)
    inventory = NativeInventory("linux", registry)

    async def exercise():
        async with connection(inventory) as client:
            pending = asyncio.create_task(client.get("/api/apps", params={"target": "mac"}))
            command = await next_command(registry, "mac", device)
            upload = f"/api/agents/mac/apps/{command['id']}"
            if phase == "icons":
                app = {"id": APP_ID, "name": "Demo", "running": False}
                assert (await client.post(upload, params={"phase": "apps"}, headers=HEADERS, json={"apps": [app]})).status_code == 204
                revision = (await asyncio.wait_for(pending, 1)).json()["revision"]
                pending = asyncio.create_task(client.get("/api/apps/icons-ready", params={"target": "mac", "revision": revision}))
                await asyncio.sleep(0)
                assert not pending.done()
            assert (await client.post(upload, params={"phase": "failed"}, headers=HEADERS)).status_code == 204
            result = await asyncio.wait_for(pending, 1)
            if phase == "apps":
                assert result.status_code == 503
            else:
                assert result.json() == {"status": "failed"}
                assert (await client.get("/api/apps", params={"target": "mac"})).json()["icon_status"] == "failed"

    asyncio.run(exercise())


def test_mac_deck_folders_use_local_config_or_send_the_id_to_the_agent(tmp_path, monkeypatch):
    project = (tmp_path / "Project").resolve()
    project.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    native = Mock()
    monkeypatch.setattr(mac, "native", native)
    settings = Settings(deck={"folders": [{"id": "project", "name": "Project", "path": str(project)}]})
    registry = AgentRegistry()
    device = heartbeat("open_folder", "app_launch", "apps")
    registry.heartbeat("mac", device)
    inventory = NativeInventory("macos", registry)
    deck = DeckActions(settings, None, "macos", registry, None, None, SimpleNamespace(catalog=lambda: []), inventory)
    action = Action(id="open_folder", params={"folder": "custom:project"})

    async def exercise():
        assert (await deck.catalog())["folders"] == [{"id": "project", "name": "Project"}]
        assert await deck.invoke(action, "hub", None) == {"effect": "opened"}
        for target in ("hub", "mac"):
            with pytest.raises(HTTPException) as exc:
                await deck.invoke(Action(id="open_folder", params={"folder": "custom:missing"}), target, None)
            assert exc.value.status_code == 409
        task = asyncio.create_task(deck.invoke(action, "mac", None))
        command = await next_command(registry, "mac", device)
        assert command["action"] == "open_folder"
        assert command["payload"] == {"folder": "custom:project"}
        registry.result("mac", UUID(command["id"]), CommandResult(ok=True))
        assert await task == {}
        inventory.store("mac", [{"id": APP_ID, "name": "Demo", "running": False}], {}, inventory.remote("mac", "apps"))
        assert await deck.invoke(Action(id="app", params={"app_id": APP_ID}), "mac", None) == {}
        command = await next_command(registry, "mac", device)
        assert command["action"] == "app_launch"
        assert command["payload"] == {"app_id": APP_ID}

    asyncio.run(exercise())
    native.assert_called_once_with("/usr/bin/open", str(project))


@pytest.mark.parametrize(("exists", "message"), [
    (False, "找不到该文件夹或无法访问"),
    (True, "无法在 Finder 中打开该文件夹"),
])
def test_remote_open_folder_failure_receipt_is_returned_as_http_409(tmp_path, monkeypatch, exists, message):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    if exists:
        (tmp_path / "Desktop").mkdir()
        monkeypatch.setattr(subprocess, "run", lambda args, **_: subprocess.CompletedProcess(
            args, 1, stdout="", stderr="Permission denied"))

    registry = AgentRegistry()
    registry.legacy_ids.add("mac")
    device = heartbeat("open_folder")
    registry.heartbeat("mac", device)
    settings = Settings(agents={"token": TOKEN})
    actions = DeckActions(settings, None, "linux", registry, None, None, None, None)
    layout = Layout.model_validate({"scenes": [{"id": "test", "title": "Test", "tiles": [
        {"steps": [{"action": {"id": "open_folder", "params": {"folder": "desktop"}}}]},
    ]}]})
    store = SimpleNamespace(read=lambda _: {"revision": 0, "layout": layout, "source": "hub"})
    app = FastAPI()
    app.state.media_client = None
    app.include_router(agents_router(registry, require_agent_token(settings.agents)))
    app.include_router(deck_router(store, actions))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://vitals.test") as client:
            scene = await client.get("/api/deck/scene/active?target=mac")
            request = asyncio.create_task(client.post("/api/deck/run", json={
                "target": "mac", "revision": 0, "scene": "test", "slot": 0, "generation": scene.json()["generation"],
            }))
            command = await next_command(registry, "mac", device)
            assert command["action"] == "open_folder"
            with TestClient(app, headers=HEADERS) as agent_client:
                process_commands(agent_client, SimpleNamespace(device_id="mac"), [command],
                                 tmp_path, None, None, None, None)
            response = await request
            assert response.status_code == 409
            assert response.json() == {"detail": message}

    asyncio.run(exercise())
