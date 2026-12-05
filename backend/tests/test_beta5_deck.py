import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest

from backend import controls_windows, native_control
from backend.agents import AgentRegistry
from backend.config import Settings
from backend.deck import Action, DeckStore, MAX_LAYOUT_BYTES, deck_router
from backend.deck_actions import DeckActions
from backend.scratchpad import Scratchpad


PREVIEW = "/api/deck/preview?target=hub"


def tile(*actions):
    return {"steps": [{"action": {"id": name, "params": params}} for name, params in actions]}


@pytest.fixture
def deck(tmp_path):
    scratch = Scratchpad(tmp_path / "fixture")
    scratch.initialize()
    store = DeckStore(scratch.connect)
    store.initialize()
    engine = DeckActions(Settings(port=3993), None, "windows", AgentRegistry(), None, None,
                         SimpleNamespace(catalog=lambda: []))
    app = FastAPI()
    app.include_router(deck_router(store, engine))
    return TestClient(app), engine


def test_draft_preview_counts_body_bytes_before_decoding(deck):
    api, _ = deck
    valid = json.dumps(tile(("screenshot", {}))).encode().ljust(MAX_LAYOUT_BYTES)
    assert api.post(PREVIEW, content=valid, headers={"Content-Type": "application/json"}).status_code == 200

    async def check():
        async def chunks(limit):
            yield b"{" + b" " * (limit - 1)
            yield b"x"
            pytest.fail("continued consuming oversized draft")

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            for method, path in (("POST", PREVIEW), ("PUT", "/api/deck"), ("POST", "/api/deck/validate")):
                for length in ({}, {"Content-Length": "1"}):
                    limit = MAX_LAYOUT_BYTES + 64 if method == "PUT" else MAX_LAYOUT_BYTES
                    reply = await client.request(method, path, content=chunks(limit), headers={"Content-Type": "application/json", **length})
                    assert reply.status_code == 413
            reply = await client.post(PREVIEW, content=b"x", headers={"Content-Length": str(MAX_LAYOUT_BYTES + 1)})
            assert reply.status_code == 413

    asyncio.run(check())


def test_maximum_valid_layout_fits_in_save_envelope(deck):
    api, _ = deck
    document = b'{"scenes":[{"id":"home","title":"Home"}]}'.ljust(MAX_LAYOUT_BYTES)
    headers = {"Content-Type": "application/json"}
    assert api.post("/api/deck/validate", content=document, headers=headers).is_success
    wrapped = b'{"revision":0,"layout":' + document + b'}'
    assert api.put("/api/deck", content=wrapped, headers=headers).is_success


def test_plugin_preview_and_execution_use_the_same_parameter_contract(deck):
    from pathlib import Path
    from backend.deck_plugins import DeckPluginRegistry
    api, engine = deck
    engine.plugins = DeckPluginRegistry(Path(__file__).resolve().parents[2] / "plugins", enabled=["obs-studio"])
    params = {"plugin_id": "obs-studio", "action_id": "switch-scene"}
    for args, status in [({}, "unconfigured"), ({"scene_name": "Studio"}, "available")]:
        assert api.post(PREVIEW, json=tile(("plugin", {**params, "args": args}))).json()["steps"][0]["status"] == status
    assert engine.plugins.find("obs-studio").module is None


def test_invalid_preview_never_echoes_submitted_values(deck):
    api, _ = deck
    secret = "private-submitted-value"
    for response in (
        api.post(PREVIEW, json=tile(("webhook", {"id": "hook", "body": secret}))),
        api.post(PREVIEW, json={secret: secret}),
        api.post(PREVIEW, content='{"' + secret, headers={"Content-Type": "application/json"}),
        api.get(PREVIEW + f"&scene=home&slot={secret}&revision=0"),
    ):
        assert response.status_code == 422
        assert isinstance(response.json()["detail"], str)
        assert secret not in response.text


def test_preview_rejects_ambiguous_url_in_drafts_and_existing_tiles(deck):
    api, _ = deck
    draft = tile(("open_url", {"url": r"https://example.org\private-token?key=secret"}))
    layout = {"scenes": [{"id": "home", "title": "Home", "tiles": [draft]}]}
    api.put("/api/deck", json={"revision": 0, "layout": layout}).raise_for_status()
    for reply in (api.post(PREVIEW, json=draft), api.get(PREVIEW + "&revision=1&scene=home&slot=0")):
        assert reply.status_code == 422
        assert "private-token" not in reply.text and "secret" not in reply.text
    normal = api.post(PREVIEW, json=tile(("open_url", {"url": "https://example.org/private-token?key=secret"})))
    assert normal.json()["steps"][0]["detail"] == "example.org"
    assert "private-token" not in normal.text and "secret" not in normal.text


def test_folder_preview_only_uses_results_from_explicit_runs(deck, monkeypatch):
    api, engine = deck
    share = "//server/share/private"
    engine.settings = Settings(deck={"folders": [{"id": "files", "name": "Files", "path": share}]})
    probe = Mock(side_effect=AssertionError("preview touched a folder"))
    monkeypatch.setattr(controls_windows, "resolve_folder", probe)
    params = {"folder": "custom:files"}
    action = Action(id="open_folder", params=params)

    def preview(folder):
        reply = api.post(PREVIEW, json=tile(("open_folder", {"folder": folder})))
        reply.raise_for_status()
        assert share not in reply.text
        return reply.json()["steps"][0]["status"]

    assert preview("desktop") == preview("custom:files") == "unknown"
    assert preview("custom:missing") == "unconfigured"
    run = Mock(return_value={"effect": "opened"})
    monkeypatch.setattr(native_control, "_local", run)
    asyncio.run(engine.invoke(action, "hub", None))
    assert preview("custom:files") == "available"
    run.side_effect = HTTPException(404, "offline")
    with pytest.raises(HTTPException):
        asyncio.run(engine.invoke(action, "hub", None))
    assert preview("custom:files") == "unavailable"
    engine.settings.deck.folders[0].path = share + "-changed"
    assert preview("custom:files") == "unknown"
    probe.assert_not_called()
    assert run.call_count == 2


def test_preview_reads_settings_once_only_for_configured_steps_with_runtime_port_fallback(deck, tmp_path, monkeypatch):
    api, engine = deck
    engine.config_path = tmp_path / "settings-fixture"
    engine.config_path.write_text("invalid JSON", encoding="utf-8")
    read = Mock(wraps=engine.settings_now)
    monkeypatch.setattr(engine, "settings_now", read)
    api.post(PREVIEW, json=tile(("screenshot", {}), ("open_folder", {"folder": "desktop"}))).raise_for_status()
    read.assert_not_called()

    engine.config_path.write_text(json.dumps({"port": "invalid", "deck": {"webhooks": [
        {"id": "notify", "name": "Hook", "url": "https://example.org/private"},
    ]}}), encoding="utf-8")
    reply = api.post(PREVIEW, json=tile(("webhook", {"id": "notify"}), ("launcher", {"id": "missing"})))
    reply.raise_for_status()
    hook, launcher = reply.json()["steps"]
    assert hook["detail"] == "example.org" and launcher["status"] == "unconfigured"
    read.assert_called_once_with()
