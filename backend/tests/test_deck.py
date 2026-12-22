import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.agents import AgentRegistry, CommandResult, Heartbeat
from backend.config import ROOT, Settings
from backend.deck import Action, DeckStore, Step, Tile, WriteLayout, deck_router
from backend.deck_actions import DeckActions, execute_macro
from backend.deck_plugins import DeckPluginRegistry
from backend.scratchpad import Scratchpad
from mac_agent.desktop_input import dispatch_input, parse_hotkey, text_units
from mac_agent.macos import execute_command


@pytest.fixture
def deck(tmp_path):
    scratchpad = Scratchpad(tmp_path)
    scratchpad.initialize()
    store = DeckStore(scratchpad.connect)
    store.initialize()
    return store


def test_ai_tasks_live_tile():
    assert Tile(kind="live", live="ai_tasks").model_dump()["live"] == "ai_tasks"
    assert Tile(kind="live", live="ai", live_source="codex", span=2).live == "ai"
    with pytest.raises(ValueError, match="AI 任务按键只能占一格"):
        WriteLayout(revision=0, layout={"scenes": [{"id": "main", "title": "Main", "tiles": [
            {"kind": "live", "live": "ai_tasks", "span": 2}]}]})


def test_layout_revisions_and_change_stream(deck):
    async def workflow():
        stream = deck.events()
        assert await anext(stream) == "data: 0\n\n"
        original = deck.read()
        original["layout"].scenes[0].title = "Shared"
        payload = WriteLayout(revision=original["revision"], layout=original["layout"])
        saved = deck.write(payload)
        assert saved["revision"] == 1
        await deck.publish(saved["revision"])
        assert await asyncio.wait_for(anext(stream), 0.3) == "data: 1\n\n"
        assert DeckStore(deck.connect).read()["layout"].scenes[0].title == "Shared"
        with pytest.raises(HTTPException) as error:
            deck.write(payload)
        assert error.value.status_code == 409
        await stream.aclose()

    asyncio.run(workflow())


def test_live_revision_rollover_keeps_edits_and_event_stream_working(deck):
    async def edit():
        ceiling = 2**53 - 1
        with deck.connect() as db:
            db.execute("UPDATE deck_layout SET revision=?", (ceiling,))
        stream = deck.events()
        assert await anext(stream) == f"data: {ceiling}\n\n"
        layout = deck.read()["layout"]
        for expected, following in [(ceiling, 1), (1, 2)]:
            result = deck.write(WriteLayout(revision=expected, layout=layout))
            assert result["revision"] == following
            await deck.publish(following)
            assert await asyncio.wait_for(anext(stream), 0.3) == f"data: {following}\n\n"
        with pytest.raises(HTTPException) as stale:
            deck.write(WriteLayout(revision=ceiling, layout=layout))
        assert stale.value.status_code == 409
        await stream.aclose()
    asyncio.run(edit())


def test_promotion_rejects_old_clients_when_staged_revision_matches_full_live_counter(tmp_path):
    from backend.tests.test_backup_portability import archive_bytes, fixture_hub
    hub = fixture_hub(tmp_path)
    deck = DeckStore(hub.store.connect)
    deck.initialize()
    with hub.store.connect() as db:
        db.execute("UPDATE deck_layout SET revision=?", (2**53 - 3,))
    hub.stage(archive_bytes(hub.store.database))
    with hub.store.connect() as db:
        db.execute("UPDATE deck_layout SET revision=?", (2**53 - 2,))
    with hub.restore_on_startup():
        view = deck.read()
        assert view["revision"] == 1
        with pytest.raises(HTTPException) as stale:
            deck.write(WriteLayout(revision=2**53 - 2, layout=view["layout"]))
        assert stale.value.status_code == 409


def test_legacy_hub_migration_and_mirroring(deck):
    layout = deck.read()["layout"]
    layout.scenes[0].title = "Legacy"
    document = layout.model_dump_json()
    with deck.connect() as db:
        db.execute("DROP TABLE deck_profiles")
        db.execute("UPDATE deck_layout SET revision=7, document=?", (document,))
    deck.initialize()
    deck.initialize()
    assert deck.read("mac") == {"device": "mac", "source": "hub", "profiles": ["hub"],
                                "revision": 7, "layout": layout}
    with deck.connect() as db:
        assert db.execute("SELECT document FROM deck_profiles WHERE device_id='hub'").fetchone()[0] == document
    layout.scenes[0].title = "Mac"
    deck.write(WriteLayout(revision=7, layout=layout), "mac")
    with deck.connect() as db:
        assert db.execute("SELECT document FROM deck_layout").fetchone()[0] == document
    layout.scenes[0].title = "Updated hub"
    deck.write(WriteLayout(revision=8, layout=layout))
    with deck.connect() as db:
        assert db.execute("SELECT document FROM deck_layout").fetchone()[0] == layout.model_dump_json()
    assert deck.read("mac")["layout"].scenes[0].title == "Mac"


def test_profile_api_uses_global_revision_and_inherits_after_delete(deck):
    app = FastAPI()
    app.include_router(deck_router(deck, None))
    client = TestClient(app)
    hub = client.get("/api/deck").json()
    url = "/api/deck?device=mac"
    existing = client.get(url)
    assert existing.headers["Cache-Control"] == "no-store"
    assert existing.json() == {**hub, "device": "mac", "source": "hub", "profiles": ["hub"]}
    layout = {"scenes": [{"id": "info", "title": "Info", "tiles": [{"kind": "live", "live": "system"}]}]}
    saved = client.put(url, json={"revision": 0, "layout": layout}).json()
    assert saved == {**client.get(url).json(), "device": "mac", "source": "mac",
                     "profiles": ["hub", "mac"], "revision": 1}
    assert saved["layout"]["scenes"][0]["tiles"][0]["live"] == "system"
    assert client.put("/api/deck", json={"revision": 0, "layout": layout}).status_code == 409
    assert client.delete("/api/deck/profiles/mac?revision=0").status_code == 409
    assert client.delete("/api/deck/profiles/hub?revision=1").status_code == 422
    missing = client.delete("/api/deck/profiles/missing?revision=1")
    assert missing.status_code == 404 and missing.json()["detail"] == "找不到该设备的 Deck 布局"
    assert client.delete("/api/deck/profiles/mac?revision=1").json() == {
        **hub, "source": "hub", "device": "mac", "revision": 2,
    }
    assert deck.notified_revision == 2


def test_profile_cap_allows_existing_profiles_to_change(deck):
    layout = deck.read()["layout"]
    for i in range(31):
        deck.write(WriteLayout(revision=i, layout=layout), f"agent-{i}")
    with pytest.raises(HTTPException) as error:
        deck.write(WriteLayout(revision=31, layout=layout), "overflow")
    assert error.value.status_code == 413
    assert deck.write(WriteLayout(revision=31, layout=layout), "agent-0")["revision"] == 32


def test_run_and_feedback_resolve_target_profile(deck):
    async def invoke(action, target, client):
        return {"action": action.id, "target": target}

    async def plugin_call(method, *args):
        return method(*args)

    actions = SimpleNamespace(target=lambda device: None, invoke=invoke, plugin_call=plugin_call,
                              plugins=SimpleNamespace(get_state=lambda plugin, state, args: state))
    app = FastAPI()
    app.state.media_client = None
    app.include_router(deck_router(deck, actions))
    client = TestClient(app)
    for revision, target, action in [(0, "hub", "mute"), (1, "mac", "screenshot")]:
        tile = {"kind": "toggle", "steps": [{"action": {"id": action}}],
                "feedback": {"plugin_id": "fixture", "feedback_id": target}}
        layout = {"scenes": [{"id": "test", "title": "Test", "tiles": [tile]}]}
        assert client.put(f"/api/deck?device={target}", json={"revision": revision, "layout": layout}).is_success
    for target, source, action in [("mac", "mac", "screenshot"), ("other", "hub", "mute"), ("hub", "hub", "mute")]:
        payload = {"revision": 2, "scene": "test", "target": target}
        generation = client.get("/api/deck/scene/active", params={"target": target}).json()["generation"]
        assert client.post("/api/deck/run", json={**payload, "slot": 0, "generation": generation}).json() == {
            "results": [{"action": action, "target": target}],
        }
        assert client.post("/api/deck/feedback", json={**payload, "slots": [0]}).json() == {"values": {"0": source}}
    assert client.post("/api/deck/feedback", json={**payload, "revision": 1, "slots": [0]}).status_code == 409


def test_clipboard_is_only_forwarded_to_clipboard_steps(deck):
    calls = []

    async def invoke(action, target, client, **kwargs):
        calls.append((action.id, kwargs))
        return {}

    actions = SimpleNamespace(target=lambda target: None, invoke=invoke)
    app = FastAPI()
    app.state.media_client = None
    app.include_router(deck_router(deck, actions))
    client = TestClient(app)
    tile = {"steps": [{"action": {"id": "mute"}}, {"action": {"id": "clipboard"}}]}
    layout = {"scenes": [{"id": "daily", "title": "Daily", "tiles": [tile]}]}
    assert client.put("/api/deck", json={"revision": 0, "layout": layout}).is_success
    selection = {"revision": 1, "scene": "daily", "slot": 0, "generation": client.get("/api/deck/scene/active").json()["generation"]}
    assert client.post("/api/deck/run", json={**selection, "clipboard": "Sample"}).is_success
    assert client.post("/api/deck/run", json={**selection, "clipboard": "x" * 20001}).status_code == 422
    assert calls == [("mute", {}), ("clipboard", {"clipboard": "Sample"})]


def test_catalog_config_and_example_plugin_round_trip(deck, monkeypatch):
    settings = Settings(deck={"enabled_plugins": ["_example"], "webhooks": [
        {"id": "check", "name": "Test check", "url": "https://example.invalid/test?secret=demo", "method": "GET"},
    ]})
    plugins = DeckPluginRegistry(ROOT / "plugins", settings.deck.enabled_plugins)
    actions = DeckActions(settings, None, "windows", AgentRegistry(), None, None, plugins)
    app = FastAPI()
    app.state.media_client = None
    app.include_router(deck_router(deck, actions))
    client = TestClient(app)
    catalog = client.get("/api/deck/catalog").json()
    assert catalog["plugins"][0]["id"] == "_example"
    assert catalog["plugins"][0]["enabled"] is True
    assert catalog["webhooks"] == [{"id": "check", "name": "Test check", "method": "GET"}]
    document = client.get("/api/deck").json()
    layout = document["layout"]
    key = {"kind": "toggle", "steps": [{"action": {"id": "plugin", "params": {
        "plugin_id": "_example", "action_id": "increment", "args": {"amount": 5},
    }}}], "feedback": {"plugin_id": "_example", "feedback_id": "at-target"}}
    layout["scenes"][0]["tiles"][0] = key
    layout["scenes"][0]["tiles"][1] = {"kind": "live", "feedback": {"plugin_id": "_example", "variable_id": "count"}}
    layout["scenes"][0]["tiles"][2] = layout["scenes"][0]["tiles"][1]
    assert client.post("/api/deck/validate", json=layout).status_code == 200
    assert client.get("/api/deck").json()["revision"] == 0
    update = {"revision": document["revision"], "layout": layout}
    saved = client.put("/api/deck", json=update)
    assert saved.status_code == 200
    assert saved.json()["revision"] == 1
    assert client.put("/api/deck", json=update).status_code == 409
    selection = {"revision": 1, "scene": "daily", "slot": 0, "generation": client.get("/api/deck/scene/active").json()["generation"]}
    assert client.post("/api/deck/run", json=selection).json() == {"results": [{"value": {"count": 5}}]}
    assert client.post("/api/deck/run", json={**selection, "revision": 0}).status_code == 409
    assert client.post("/api/deck/feedback", json={"revision": 1, "scene": "daily", "slots": [0, 1]}).json() == {
        "values": {"0": True, "1": 5},
    }
    plugin = plugins.find("_example")
    failures = []

    def fail(*args):
        failures.append(args)
        raise RuntimeError("fixture private credential")

    monkeypatch.setattr(plugin.module, "get_state", fail)
    monkeypatch.setattr(plugin.module, "get_variables", fail)
    feedback = {"revision": 1, "scene": "daily", "slots": [0, 1, 2]}
    assert client.post("/api/deck/feedback", json=feedback).json() == {
        "values": {str(slot): {"error": "plugin_error"} for slot in feedback["slots"]},
    }
    assert len(failures) == 2  # Both variable tiles share one plugin call, including failures.
    plugins.update("_example", False, {})
    assert client.post("/api/deck/feedback", json=feedback).json() == {
        "values": {str(slot): {"error": "plugin_unavailable"} for slot in feedback["slots"]},
    }
    layout["scenes"][0]["tiles"][0] = {"kind": "folder", "page": "missing"}
    assert client.post("/api/deck/validate", json=layout).status_code == 422


def test_wide_tile_round_trips_with_legacy_tiles_and_reserved_slot(deck):
    actions = DeckActions(Settings(), None, "windows", AgentRegistry(), None, None, None)
    app = FastAPI()
    app.include_router(deck_router(deck, actions))
    client = TestClient(app)
    legacy = {"kind": "live", "live": "cpu"}
    layout = {"scenes": [{"id": "daily", "title": "Daily", "grid": "3x2", "tiles": [
        {**legacy, "span": 2}, None, legacy,
    ]}]}
    normalized = client.post("/api/deck/validate", json=layout)
    assert normalized.status_code == 200
    tiles = normalized.json()["scenes"][0]["tiles"]
    assert [tile["span"] if tile else None for tile in tiles] == [2, None, 1]
    saved = client.put("/api/deck", json={"revision": 0, "layout": layout})
    assert saved.status_code == 200
    assert client.get("/api/deck").json() == saved.json()
    assert DeckStore(deck.connect).read()["layout"].tile("daily", 0).span == 2
    assert DeckStore(deck.connect).read()["layout"].tile("daily", 2).span == 1


@pytest.mark.parametrize("tiles, grid", [
    ([2, 1], "3x2"), ([None, None, 2], "3x2"), ([None] * 5 + [2], "3x2"),
    ([None] * 6 + [1], "3x2"), ([3], "4x3"), ([True], "4x3"),
])
def test_deck_rejects_overlapping_out_of_grid_or_invalid_widths(deck, tiles, grid):
    app = FastAPI()
    app.include_router(deck_router(deck, None))
    client = TestClient(app)
    layout = {"scenes": [{"id": "daily", "title": "Daily", "grid": grid, "tiles": [
        None if span is None else {"kind": "live", "live": "cpu", "span": span} for span in tiles
    ]}]}
    assert client.post("/api/deck/validate", json=layout).status_code == 422
    assert client.put("/api/deck", json={"revision": 0, "layout": layout}).status_code == 422


@pytest.mark.anyio
async def test_deck_audio_sets_both_channels_and_waits_for_remote_receipt(deck):
    calls = []

    async def set_volume(client, change):
        calls.append(change.model_dump(exclude_none=True))
        return calls[-1]

    registry = AgentRegistry()
    registry.heartbeat("test-mac", Heartbeat(name="Test Mac", os="macos", timestamp=datetime.now(timezone.utc),
                                               volume={"percent": 40, "input_percent": 17, "input_muted": False}))
    actions = DeckActions(Settings(), None, "windows", registry, None, SimpleNamespace(set_volume=set_volume), None)
    app = FastAPI()
    app.state.media_client = None
    app.include_router(deck_router(deck, actions))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        change = {"percent": 61, "input_muted": True}
        assert (await client.post("/api/deck/audio", json=change)).json() == change
        assert calls == [change]
        stream = registry.stream("test-mac")
        assert await anext(stream) == b": connected\n\n"
        task = asyncio.create_task(client.post("/api/deck/audio?target=test-mac", json=change))
        try:
            for action, payload in [("volume_set", {"percent": 61}), ("input_volume_mute", {"muted": True})]:
                event = await asyncio.wait_for(anext(stream), 1)
                command = json.loads(event.split(b"data: ", 1)[1])
                assert command["action"] == action and command["payload"] == payload
                assert not task.done()
                registry.result("test-mac", UUID(command["id"]), CommandResult(ok=True))
            assert (await asyncio.wait_for(task, 1)).status_code == 204
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await stream.aclose()
        assert (await client.post("/api/deck/audio", json={"percent": True})).status_code == 422


def test_macro_orders_delays_and_stops_on_error():
    async def workflow():
        events = []

        async def invoke(action):
            events.append(action.id)
            if action.id == "text":
                raise RuntimeError("stop")

        async def delay(seconds):
            events.append(seconds)

        steps = [
            Step(action=Action(id="hotkey", params={"shortcut": "ctrl+c"})),
            Step(action=Action(id="text", params={"text": "Sample"}), delay_ms=300),
            Step(action=Action(id="focus", params={"action": "start"})),
        ]
        with pytest.raises(RuntimeError, match="stop"):
            await execute_macro(steps, invoke, delay)
        assert events == ["hotkey", 0.3, "text"]

    asyncio.run(workflow())


def test_native_shortcuts_and_snippets_dispatch_without_shell(monkeypatch):
    monkeypatch.setattr("mac_agent.keyboard_policy.require_enabled", lambda: None)
    monkeypatch.setattr("mac_agent.keyboard_policy.audit", lambda *args: None)
    calls = []
    monkeypatch.setattr("mac_agent.desktop_input.windows_input", lambda *args: calls.append(("windows", *args)))
    monkeypatch.setattr("mac_agent.desktop_input.mac_input", lambda *args: calls.append(("macos", *args)))
    dispatch_input("windows", preset="desktop_right")
    execute_command("deck_keyboard", {"preset": "switch_app"})
    execute_command("deck_keyboard", {"text": "中𐐀"})
    assert calls == [
        ("windows", ["ctrl", "win"], "right", None),
        ("macos", ["cmd"], "tab", None),
        ("macos", [], None, "中𐐀"),
    ]
    assert text_units("中𐐀") == [0x4E2D, 0xD801, 0xDC00]
    for value in ("ctrl+win+cmd+d", "ctrl+unknown", "ctrl+escape+tab", "cmd+"):
        with pytest.raises(ValueError):
            parse_hotkey(value)


def test_remote_input_requires_capable_mac_and_waits_for_receipt():
    registry = AgentRegistry()
    plugins = DeckPluginRegistry(ROOT / "plugins", ())
    actions = DeckActions(Settings(), None, "windows", registry, None, None, plugins)
    now = datetime.now(timezone.utc)
    device = Heartbeat(name="Test Mac", os="macos", timestamp=now)
    registry.heartbeat("test-mac", device)
    action = Action(id="preset", params={"preset": "mission_control"})

    async def workflow():
        with pytest.raises(HTTPException) as error:
            await actions.invoke(action, "test-mac", None)
        assert error.value.status_code == 409
        registry.heartbeat("test-mac", device.model_copy(update={"capabilities": ["deck_keyboard"]}))
        task = asyncio.create_task(actions.invoke(action, "test-mac", None))
        await asyncio.sleep(0)
        command = registry.heartbeat("test-mac", device)["commands"][0]
        assert command["payload"]["preset"] == "mission_control"
        registry.result("test-mac", UUID(command["id"]), CommandResult(ok=True))
        assert await asyncio.wait_for(task, 0.4) == {}

    asyncio.run(workflow())
