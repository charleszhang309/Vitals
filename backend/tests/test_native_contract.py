import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from backend import host_features
from backend.agents import AgentRegistry, Heartbeat
from backend.config import DeckConfig
from backend.control_models import ReadBrightnessCommand
from backend.deck import Tile, default_layout
from backend.deck_actions import BUILTINS, parameters
from backend.setup_api import deck_patch
from mac_agent.desktop_input import PRESETS


def test_native_deck_fields_and_backwards_compatibility():
    assert default_layout().scenes[0].tiles[2].steps[0].action.params == {"preset": "region_screenshot"}
    assert PRESETS["region_screenshot"] == {"windows": "win+shift+s", "macos": "cmd+shift+4"}
    for preset in ("screenshot_area", "snipping_tool", "switch_app"):
        assert parameters("preset", {"preset": preset}).preset == preset
    assert parameters("screenshot", {}).model_dump() == {}
    for kind, source in [("peripherals", "lowest"), ("peripherals", "mouse_1"), ("ai", "claude"),
                         ("memory", "ignored"), ("network", None)]:
        tile = Tile(kind="live", live=kind, live_source=source)
        assert Tile.model_validate_json(tile.model_dump_json()) == tile
    for kind, source in [("peripherals", "../mouse"), ("ai", "unknown"), ("network", "a" * 49)]:
        with pytest.raises(ValidationError):
            Tile(kind="live", live=kind, live_source=source)
    assert {"app", "brightness", "appearance", "dnd", "app_volume", "app_mute", "window_topmost", "open_folder"} <= BUILTINS.keys()
    with pytest.raises(ValueError):
        parameters("app", {"app_id": "../program.exe"})


def test_saved_folders_can_be_missing_but_setup_requires_existing_paths(tmp_path):
    entry = {"name": "Studio", "id": "studio", "path": str(tmp_path)}
    assert DeckConfig(folders=[entry]).folders[0].path == str(tmp_path.resolve())
    missing = dict(entry, path=str(tmp_path / "absent"))
    assert DeckConfig.model_validate({"folders": [missing]}).folders[0].path == missing["path"]
    for current in ({}, {"folders": [entry]}):
        with pytest.raises(HTTPException) as rejected:
            deck_patch(current, {"folders": [missing]})
        assert rejected.value.status_code == 422
    for entries in [[entry, entry], [dict(entry, path="relative")]]:
        with pytest.raises(ValidationError):
            DeckConfig(folders=entries)


def test_folder_config_and_deck_action_accept_the_same_custom_ids(tmp_path):
    for folder_id in ("studio", "0-kit_v2", "a" * 48):
        folder = DeckConfig(folders=[{"id": folder_id, "name": "Studio", "path": str(tmp_path)}]).folders[0]
        assert parameters("open_folder", {"folder": f"custom:{folder.id}"}).folder == f"custom:{folder_id}"
    for folder_id in ("_studio", "-studio", "Studio", "a" * 49):
        with pytest.raises(ValidationError):
            DeckConfig(folders=[{"id": folder_id, "name": "Studio", "path": str(tmp_path)}])
        with pytest.raises(ValueError):
            parameters("open_folder", {"folder": f"custom:{folder_id}"})


def test_legacy_heartbeat_and_extended_limits():
    payload = {"name": "test", "timestamp": datetime.now(timezone.utc), "os": "macos"}
    legacy = Heartbeat(**payload)
    assert legacy.peripherals == [] and legacy.dnd is None and legacy.appearance is None
    registry = AgentRegistry()
    registry.heartbeat("mac", legacy)
    with pytest.raises(HTTPException) as unavailable:
        registry.enqueue("mac", ReadBrightnessCommand())
    assert unavailable.value.status_code == 409
    assert len(Heartbeat(**payload, capabilities=["apps"] * 32).capabilities) == 32
    with pytest.raises(ValidationError):
        Heartbeat(**payload, capabilities=["apps"] * 33)
    with pytest.raises(ValidationError):
        Heartbeat(**payload, appearance="automatic")


def test_capability_discovery_single_flight_and_retry_after_ten_minutes(monkeypatch):
    now = [1]
    monkeypatch.setattr(host_features, "monotonic", lambda: now[0])
    def broken(_platform):
        raise OSError
    monkeypatch.setattr(host_features, "control_capabilities", broken)
    inventory = AsyncMock()
    inventory.capabilities.return_value = ["apps"]
    features = host_features.HostFeatures({"platform": "windows"}, inventory)
    async def check():
        assert await asyncio.gather(features.refresh(), features.refresh()) == [["apps"], ["apps"]]
        assert inventory.capabilities.await_count == 1
        now[0] += 600
        monkeypatch.setattr(host_features, "control_capabilities", lambda _: ["brightness"])
        assert await features.refresh() == ["apps", "brightness"]
        assert inventory.capabilities.await_count == 2
    asyncio.run(check())
