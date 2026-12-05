import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from fastapi import HTTPException
import pytest

from backend.agents import AgentRegistry, Heartbeat
from backend.config import Settings
from backend.deck import Step
from backend.deck_actions import DeckActions


@pytest.mark.parametrize("relative_audio", [True, False], ids=["current", "legacy"])
def test_deck_waits_for_native_audio_after_viewing_an_idle_mac(relative_audio):
    registry = AgentRegistry()
    engine = DeckActions(Settings(), None, "windows", registry, None, None, None)
    engine.remote = Mock(side_effect=AssertionError("queued a command from an idle snapshot"))
    now = datetime.now(timezone.utc)
    beat = Heartbeat(name="Mac", os="macos", timestamp=now, volume_checked_at=now,
                     capabilities=["scene_control_v2"] if relative_audio else [],
                     volume={"percent": 71, "muted": True, "device_id": "old"})
    steps = [Step(action={"id": "mute"}), Step(action={"id": "volume", "params": {"step": 5}})]
    headers = {}
    registry.heartbeat("mac", beat, cadence_headers=headers)
    assert headers["X-Vitals-Sample-Detail"] == "idle"
    assert registry.list(viewed_target="mac")[0]["snapshot"]["audio_refresh_pending"]
    registry.heartbeat("mac", beat, cadence_headers=headers)
    assert headers["X-Vitals-Sample-Detail"] == "live"
    pending_status = "unknown" if relative_audio else "unavailable"
    assert [row["status"] for row in asyncio.run(engine.preview(steps, "mac"))["steps"]] == [pending_status] * 2
    for step in steps:
        with pytest.raises(HTTPException) as denied:
            asyncio.run(engine.invoke(step.action, "mac", None))
        assert denied.value.status_code == 409
    with pytest.raises(HTTPException) as denied:
        asyncio.run(engine.set_faders("mac", None, {"percent": 75}))
    assert denied.value.status_code == 409
    empty = beat.model_copy(update={"volume": None, "volume_checked_at": None})
    registry.heartbeat("mac", empty, cadence_headers=headers)
    assert registry.list()[0]["snapshot"]["audio_refresh_pending"]
    beat.volume_checked_at = now + timedelta(seconds=1)
    beat.volume.device_id, beat.volume.percent = "new", 12
    registry.heartbeat("mac", beat, cadence_headers=headers)
    assert "audio_refresh_pending" not in registry.list()[0]["snapshot"]
    refreshed_status = "available" if relative_audio else "unavailable"
    assert [row["status"] for row in asyncio.run(engine.preview(steps, "mac"))["steps"]] == [refreshed_status] * 2


def test_legacy_mac_can_leave_adaptive_sampling_without_an_audio_timestamp():
    registry = AgentRegistry()
    beat = Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc), volume={"percent": 30})
    registry.heartbeat("mac", beat, cadence_headers={})
    assert registry.list()[0]["snapshot"]["audio_refresh_pending"]
    registry.heartbeat("mac", beat)
    assert "audio_refresh_pending" not in registry.list()[0]["snapshot"]
