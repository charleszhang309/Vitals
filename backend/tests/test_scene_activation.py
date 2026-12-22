import asyncio
import json
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.agents import (SCENE_COMMAND_CAPABILITY, AgentRegistry, CommandResult, Heartbeat, ReadSceneCommand,
                            SceneDispatch, SceneReading, agents_router, require_agent_token)
from backend.config import Settings
from backend.deck import DeckStore, deck_router
from backend.deck_actions import DeckActions
from backend.native_inventory import NativeInventory
from backend.scratchpad import Scratchpad
from mac_agent import agent, macos, native_bridge, native_inventory as mac_apps, playback
from mac_agent.core_audio import AudioPropertyError, CoreAudio


def step(op, **params):
    return {"action": {"id": op, "params": params}}


def setup(tmp_path, steps, target="hub", *, engine=None):
    scratch = Scratchpad(tmp_path)
    scratch.initialize()
    store = DeckStore(scratch.connect)
    store.initialize()
    volume = {"device_id": "speakers", "input_device_id": "mic", "percent": 35, "muted": False, "input_muted": False}
    def read_audio(_, field):
        return {"identity": volume["input_device_id" if field.startswith("input_") else "device_id"], "value": volume[field]}

    async def write_audio(client, change):
        if read_audio(client, change.field) != change.expected.model_dump():
            return None
        volume[change.field] = change.value
        return volume[change.field]

    media = SimpleNamespace(read_scene_audio=AsyncMock(side_effect=read_audio), scene_audio=AsyncMock(side_effect=write_audio))
    actions = engine or SimpleNamespace(platform="windows", media=media, invoke=AsyncMock(return_value={"effect": "opened"}),
                                        target=lambda t: ("windows", None) if t == "hub" else ("macos", {}),
                                        settings_now=lambda: SimpleNamespace(launchers=[]))
    app = FastAPI()
    app.state.media_client = None
    app.include_router(deck_router(store, actions))
    client = TestClient(app)
    layout = {"scenes": [{"id": "work", "title": "Work", "restore_on_leave": True, "on_enter": steps},
                         {"id": "home", "title": "Home"}]}
    assert client.put("/api/deck", json={"revision": 0, "layout": layout}).is_success
    def activate(scene, revision=1):
        generation = client.get("/api/deck/scene/active", params={"target": target}).json()["generation"]
        return client.post("/api/deck/scene/activate", json={"scene": scene, "target": target, "revision": revision,
                                                           "expected_generation": generation}).json()
    return app, client, actions, volume, activate


def remote_setup(tmp_path, steps, *capabilities, platform="linux"):
    agents = AgentRegistry()
    heartbeat = Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc),
                          capabilities=["scene_control_v2", SCENE_COMMAND_CAPABILITY, *capabilities])
    agents.heartbeat("mac", heartbeat)
    inventory = NativeInventory("linux", agents)
    engine = DeckActions(Settings(), None, platform, agents, None, None, None, inventory)
    app, client, _, volume, activate = setup(tmp_path, steps, "mac", engine=engine)
    return app, client, agents, heartbeat, inventory, volume, activate


async def next_command(agents, snapshot):
    async with asyncio.timeout(2):
        while not (commands := agents.heartbeat("mac", snapshot)["commands"]):
            await asyncio.sleep(.002)
    command, = commands
    return command


def acknowledge(agents, command, **result):
    agents.result("mac", UUID(command["id"]), CommandResult(**result))


def test_stored_playlist_skips_only_that_step(tmp_path):
    _, client, actions, volume, activate = setup(tmp_path, [])
    layout = client.get("/api/deck").json()["layout"]
    steps = [step("volume", step=10), step("plugin", plugin_id="music-plus", action_id="open-playlist"), step("mute")]
    layout["scenes"][0]["on_enter"] = steps
    assert client.post("/api/deck/validate", json=layout).status_code == 422

    def store_legacy():
        with Scratchpad(tmp_path).connect() as db:
            db.execute("UPDATE deck_profiles SET document=? WHERE device_id='hub'", (json.dumps(layout),))

    steps.append(step("screenshot"))
    store_legacy()
    assert "detail" in activate("work")
    assert volume["percent"] == 35
    steps.pop()
    store_legacy()
    result = activate("work")
    assert result["enter_error"] is None and volume["percent"] == 45 and volume["muted"]
    actions.invoke.assert_not_awaited()
    notice = {"status": "skipped", "detail": "场景进入时已跳过打开歌单"}
    assert result["results"][1] == notice
    assert client.get("/api/deck/scene/active").json()["results"] == [notice]


def test_save_migrates_only_existing_playlist_entries_once(tmp_path):
    _, client, _, _, _ = setup(tmp_path, [])
    layout = client.get("/api/deck").json()["layout"]
    playlist = step("plugin", plugin_id="music-plus", action_id="open-playlist")
    work, home = layout["scenes"]
    work["on_enter"] = [step("mute"), playlist, step("volume", step=10)]
    work["tiles"] = [{"title": "Playlist", "steps": [playlist]}]

    def save(revision=1):
        return client.put("/api/deck", json={"revision": revision, "layout": layout})

    assert save().status_code == 422
    with Scratchpad(tmp_path).connect() as db:
        db.execute("UPDATE deck_profiles SET document=? WHERE device_id='hub'", (json.dumps(layout),))
    for scene in (work, home):
        scene["on_enter"].append(playlist)
        assert save().status_code == 422
        scene["on_enter"].pop()
    assert save(0).status_code == 409
    work["tiles"][0]["title"] = "Renamed"
    result = save().json()
    assert result["playlist_removed"] is True
    layout = result["layout"]
    edited = layout["scenes"][0]
    assert [s["action"]["id"] for s in edited["on_enter"]] == ["mute", "volume"]
    assert edited["tiles"][0]["title"] == "Renamed"
    assert edited["tiles"][0]["steps"][0]["action"] == playlist["action"]
    loaded = client.get("/api/deck").json()
    assert loaded["layout"] == layout and "playlist_removed" not in loaded
    saved = save(2)
    assert saved.is_success and "playlist_removed" not in saved.json()
    edited["on_enter"].append(playlist)
    assert save(3).status_code == 422


def test_enter_restore_and_user_changes(tmp_path):
    steps = [step("volume", step=10), step("volume", step=10), step("mute"), step("mute", direction="input"),
             step("app", app_id="a" * 64)]
    _, _, actions, volume, activate = setup(tmp_path, steps)
    first = activate("work")
    assert first["enter_error"] is None and len(first["results"]) == 5
    assert volume["percent"] == 55 and volume["muted"] and volume["input_muted"]
    assert activate("work")["noop"] and actions.invoke.await_count == 1
    volume["muted"] = False
    report = {r["field"]: r["status"] for r in activate("home")["restore"]}
    assert report == {"input_muted": "restored", "muted": "skipped", "percent": "restored"}
    assert volume["percent"] == 35 and not volume["muted"] and not volume["input_muted"]


def test_failed_restore_continues_and_unchanged_save_keeps_snapshot(tmp_path, caplog):
    _, client, actions, volume, activate = setup(tmp_path, [step("volume", step=10), step("mute")])
    activate("work")
    write_audio = actions.media.scene_audio.side_effect
    async def broken_bridge(client, change):
        if change.field == "muted":
            raise HTTPException(503, "private")
        return await write_audio(client, change)
    actions.media.scene_audio.side_effect = broken_bridge
    assert [r["status"] for r in activate("home")["restore"]] == ["failed", "restored"]
    assert "Scene restore failed" in caplog.text and "private" not in caplog.text
    actions.media.scene_audio.side_effect = write_audio
    activate("work")
    loaded = client.get("/api/deck").json()
    assert client.put("/api/deck", json={"revision": 1, "layout": loaded["layout"]}).is_success
    assert activate("work", 2)["noop"]
    assert activate("home", 2)["restore"] and volume["percent"] == 35
    assert "detail" in activate("work", 1)


@pytest.mark.parametrize("paired,manual,permitted", [(True, False, False), (False, True, False), (True, True, True)])
def test_shared_scene_power_requires_manual_paired_request(tmp_path, paired, manual, permitted):
    from backend.control import power_host_request
    _, client, actions, _, _ = setup(tmp_path, [step("power", mode="balanced")])
    actions.power = Mock()
    actions.power.active_power.return_value = {"guid": "one", "mode": None, "overlay": {"active": None}}
    def apply(*args):
        if not power_host_request.get():
            raise HTTPException(403, "host only")
        return ("one", "balanced", None)
    actions.power.scene_power.side_effect = apply
    token = power_host_request.set(paired)
    try:
        generation = client.get("/api/deck/scene/active").json()["generation"]
        result = client.post("/api/deck/scene/activate", params={"manual": True} if manual else {},
                             json={"scene": "work", "revision": 1, "expected_generation": generation})
        error = result.json()["enter_error"]
        assert error is None if permitted else error["detail"] == "host only"
    finally:
        power_host_request.reset(token)


def test_automatic_exit_can_undo_only_the_recorded_host_power_change(tmp_path):
    from backend.control import power_host_request
    _, client, actions, _, activate = setup(tmp_path, [step("power", mode="balanced")])
    layout = client.get("/api/deck").json()["layout"]
    layout["scenes"][1].update(restore_on_leave=True, on_enter=[step("power", mode="balanced")])
    client.put("/api/deck", json={"revision": 1, "layout": layout}).raise_for_status()
    original = ("one", None, "original")
    applied = ("one", "balanced", "new")
    state = original
    actions.power = Mock()
    actions.power.active_power.side_effect = lambda: {"guid": state[0], "mode": state[1], "overlay": {"active": state[2]}}

    def write(expected, wanted):
        nonlocal state
        if not power_host_request.get():
            raise HTTPException(403, "host only")
        assert expected == state
        state = applied if wanted == "balanced" else wanted
        return state

    actions.power.scene_power.side_effect = write
    token = power_host_request.set(True)
    try:
        generation = client.get("/api/deck/scene/active").json()["generation"]
        entered = client.post("/api/deck/scene/activate?manual=true", json={
            "scene": "work", "revision": 2, "expected_generation": generation})
        assert entered.json()["enter_error"] is None and state == applied
    finally:
        power_host_request.reset(token)
    left = activate("home", 2)
    assert state == original and left["restore"][0]["status"] == "restored"
    assert left["enter_error"]["detail"] == "host only"


def test_scene_selector_requires_targets_resolved_profile(tmp_path):
    _, client, _, _, _ = setup(tmp_path, [])
    shared = client.get("/api/deck").json()
    params = {"device": "hub", "target": "mac"}
    assert client.get("/api/deck/scene/active", params=params).status_code == 200
    client.put("/api/deck?device=mac", json={"revision": 1, "layout": shared["layout"]}).raise_for_status()
    assert client.get("/api/deck/scene/active", params=params).status_code == 404
    active = client.get("/api/deck/scene/active?target=mac").json()
    assert client.post("/api/deck/scene/activate", json={**params, "revision": 2, "scene": "work",
                       "expected_generation": active["generation"]}).status_code == 404


@pytest.mark.parametrize("start", ["playing", "paused"])
def test_two_media_toggles_have_no_net_undo(start):
    from backend.deck_scenes import ActiveScene, Setting
    active = ActiveScene("work")
    track = Setting("media", "player/song")
    middle = "paused" if start == "playing" else "playing"
    active.record(track, start, middle)
    active.record(track, middle, start)
    assert not active.changes


def test_failed_scene_fan_dispatch_retains_partial_plan_change(tmp_path):
    from backend.control import SceneFanError
    _, _, actions, _, activate = setup(tmp_path, [step("power", mode="quiet"), step("mute")])
    actions.power = Mock()
    actions.power.active_power.return_value = {"guid": "first", "mode": "balanced", "overlay": {"active": None}}
    before, after = ("first", "balanced", None), ("second", "quiet", None)
    actions.power.scene_power.side_effect = [SceneFanError(after), before]
    assert activate("work")["enter_error"]["step"] == 0
    actions.media.scene_audio.assert_not_awaited()
    assert activate("home")["restore"][0]["status"] == "restored"
    actions.power.scene_power.assert_called_with(after, before)


def test_partial_enter_and_replay(tmp_path):
    _, _, actions, volume, activate = setup(tmp_path, [step("volume", step=5), step("launcher", id="absent"), step("mute")])
    actions.invoke.side_effect = HTTPException(404, "missing")
    result = activate("work")
    assert result["enter_error"] == {"step": 1, "detail": "missing"}
    assert activate("work")["noop"] and volume["percent"] == 40 and not volume["muted"]
    assert activate("home")["restore"][0]["status"] == "restored" and volume["percent"] == 35


def test_power_and_individual_app_streams(tmp_path, monkeypatch):
    steps = [step("power", mode="balanced"), step("app_volume", app="mix.exe", step=10), step("app_mute", app="mix.exe")]
    _, _, actions, _, activate = setup(tmp_path, steps)
    original = ("original-guid", None, None)
    power = [original]
    def set_power(expected, wanted):
        assert expected == power[0]
        power[0] = wanted if isinstance(wanted, tuple) else ("balanced-guid", wanted, None)
        return power[0]
    actions.power = SimpleNamespace(
        active_power=lambda: dict(guid=power[0][0], mode=power[0][1], overlay={"active": None}),
        scene_power=set_power)
    streams = {"l": {"percent": 20, "muted": False}, "r": {"percent": 50, "muted": True}}
    def app_audio(app, individual=False, stream=None, expected=None, **change):
        assert app == "mix.exe"
        if individual:
            return [dict(row, stream=id_, name="Mix", active=True) for id_, row in streams.items()]
        prop, value = next(iter(change.items()))
        if streams[stream][prop] == expected:
            streams[stream][prop] = value
            return streams[stream]
    monkeypatch.setattr("backend.deck_scenes.controls_windows.app_audio", app_audio)
    assert activate("work")["enter_error"] is None
    assert streams["l"] == streams["r"] == {"percent": 60, "muted": True}
    streams["r"]["percent"] = 12
    report = activate("home")["restore"]
    assert power[0] == original and any(r["status"] == "skipped" for r in report)
    assert streams == {"l": {"percent": 20, "muted": False}, "r": {"percent": 12, "muted": True}}


def test_agent_fresh_conditional_writes_and_device_identity(tmp_path):
    _, _, agents, heartbeat, _, volume, activate = remote_setup(tmp_path, [step("volume", step=8), step("mute")])
    enqueue = agents.enqueue
    seen = []

    def deliver(target, cmd, **kwargs):
        receipt = enqueue(target, cmd, **kwargs)
        field = cmd.payload.field
        delivered, = agents.heartbeat(target, heartbeat)["commands"]
        seen.append(delivered["scene_generation"])
        assert delivered["scene_epoch"] == agents.scene_epoch and "valid_for_ms" not in delivered
        current = SceneReading(identity=volume["device_id"], value=volume[field])
        value = False
        if isinstance(cmd, ReadSceneCommand):
            value = current
        elif current == cmd.payload.expected:
            wanted = cmd.payload.value
            volume[field] = 44 if wanted == 43 else wanted
            value = SceneReading(identity=current.identity, value=volume[field])
        acknowledge(agents, delivered, ok=True, value=value)
        return receipt

    agents.enqueue = deliver
    assert activate("work")["device"] == "hub" and volume["percent"] == 44
    volume["muted"] = False
    assert [r["status"] for r in activate("home")["restore"]] == ["skipped", "restored"]
    assert volume["percent"] == 35 and seen == [1] * 4 + [2] * 2
    activate("work")
    volume["device_id"] = "headphones"
    assert all(r["status"] == "skipped" for r in activate("home")["restore"])


@pytest.mark.parametrize("mic_change", ["none", "unmuted", "switched", "disappeared"])
def test_mac_scene_two_cycles_with_manual_output_change(tmp_path, monkeypatch, mic_change):
    steps = [step("volume", step=-5), step("mute", direction="input"), step("media", action="toggle")]
    _, _, agents, _, _, _, activate = remote_setup(tmp_path, steps, platform="windows")
    # A duplex device can share a HAL ID across input and output.
    defaults = {"dOut": 12, "dIn ": 12}
    properties = {(12, "outp", "volm"): .35, (12, "outp", "mute"): 0,
                  (12, "inpt", "volm"): .4, (12, "inpt", "mute"): 0,
                  (34, "inpt", "volm"): .55, (34, "inpt", "mute"): 0}
    native_writes = []

    def read(device, selector, scope, kind, element=0):
        if device == 1 and scope == "glob" and selector in defaults:
            return defaults[selector]
        if element == 0 and (device, scope, selector) in properties:
            return properties[device, scope, selector]
        raise AudioPropertyError("Property unavailable")

    def write(device, selector, value, *, scope, element):
        assert device == 12 and element == 0 and (device, scope, selector) in properties
        native_writes.append((scope, selector))
        properties[device, scope, selector] = value.value

    audio = CoreAudio.__new__(CoreAudio)
    audio.read, audio.write, audio.property_settable = read, write, Mock(return_value=True)
    audio.add_listener = audio.remove_listener = Mock(return_value=0)

    def settable(_, _address, result):
        result._obj.value = 1
        return 0

    audio.is_settable = settable
    monkeypatch.setattr(macos, "core_audio", lambda: audio)
    monkeypatch.setattr(macos, "native", lambda *_: "")
    monkeypatch.setattr(macos, "audio_tool", lambda: "switch-audio")

    def audio_devices(tool, direction):
        if direction == "output":
            return {"speakers": ("Speakers", "12")}
        return {"mic-a": ("Microphone A", "12"), "mic-b": ("Microphone B", "34")}

    monkeypatch.setattr(macos, "audio_devices", audio_devices)
    sampler = macos.Sampler()
    sampler.watch_audio(lambda: None)
    monkeypatch.setattr(sampler, "sample_hardware", lambda: {})
    monkeypatch.setattr(sampler.playback, "sample", lambda: None)
    monkeypatch.setattr(agent.keyboard_policy, "status", lambda: {})
    monkeypatch.setattr(agent.screenshot, "screen_recording_allowed", lambda: False)
    track = {"source": "music", "identity": "track", "status": "playing"}
    monkeypatch.setattr(playback, "read_playback", lambda **_: playback.ActiveTrack({}, track))

    def change_playback(script, action, player, expected, identity, wanted, *args, **kwargs):
        assert (action, player, identity) == ("scene", "music", "track")
        if expected != track["status"]:
            return "skipped"
        track["status"] = wanted
        return wanted

    monkeypatch.setattr(playback, "javascript", change_playback)
    inbox, media_refresh, audio_refresh = agent.SceneInbox(), Event(), agent.AudioRefresh()
    config = SimpleNamespace(device_id="mac", device_name="Mac")
    enqueue = agents.enqueue
    mic_commands = []
    traffic = []

    def hub(request):
        if request.url.path.endswith("/heartbeat"):
            traffic.append("heartbeat")
            reply = agents.heartbeat("mac", Heartbeat.model_validate_json(request.content))
            return httpx.Response(200, json=reply, headers=agents.scene_clock_headers())
        identifier = UUID(request.url.path.split("/")[-2])
        result = CommandResult.model_validate_json(request.content)
        traffic.append("skipped" if result.value is False else "receipt")
        agents.result("mac", identifier, result)
        return httpx.Response(204)

    def deliver(target, command, **kwargs):
        receipt = enqueue(target, command, **kwargs)
        publisher.hardware({}, publisher.revision(), None)
        commands = inbox.get_nowait()
        delivered_at = len(traffic)
        if command.action == "scene_write" and command.payload.field == "input_muted":
            mic_commands.append(command.payload.expected.value)
        agent.process_commands(client, config, commands, tmp_path, None, None, publisher, media_refresh,
                               sampler.invalidate_volume, scene_inbox=inbox, audio_refresh=audio_refresh)
        if command.action == "scene_write" and "skipped" in traffic[delivered_at:]:
            assert traffic[delivered_at:] == ["skipped"]
        return receipt

    def displayed_volume():
        return agents.list()[0]["snapshot"]["volume"]

    with httpx.Client(base_url="http://hub", transport=httpx.MockTransport(hub)) as client:
        publisher = agent.SnapshotPublisher(client, config, None, inbox)

        def hardware_heartbeat():
            stopped = Mock()
            stopped.is_set.side_effect = [False, True]
            agent.hardware_heartbeats(publisher, sampler, SimpleNamespace(ident=1), stopped, Event(), audio_refresh)

        hardware_heartbeat()
        monkeypatch.setattr(agents, "enqueue", deliver)
        for cycle in (1, 2):
            assert activate("work")["enter_error"] is None
            assert round(properties[12, "outp", "volm"] * 100) == displayed_volume()["percent"] == 30
            assert properties[12, "inpt", "mute"] == 1 and displayed_volume()["input_muted"] is True
            hardware_heartbeat()
            assert sampler.cached_volume["input_muted"] is True
            assert sampler.volume_expires > macos.monotonic()
            assert track["status"] == "paused"
            if cycle == 2:
                properties[12, "outp", "volm"] = .45
                if mic_change == "unmuted":
                    properties[12, "inpt", "mute"] = 0
                elif mic_change in ("switched", "disappeared"):
                    defaults["dIn "] = 34 if mic_change == "switched" else 0

            report = {row["field"]: row for row in activate("home")["restore"]}
            skip_mic = cycle == 2 and mic_change != "none"
            assert {field: row["status"] for field, row in report.items()} == {
                "media": "restored", "input_muted": "skipped" if skip_mic else "restored",
                "percent": "restored" if cycle == 1 else "skipped",
            }
            assert report["input_muted"].get("detail") == (
                "audio_device_changed" if cycle == 2 and mic_change in ("switched", "disappeared") else None
            )
            assert track["status"] == "playing"
            expected_output = 35 if cycle == 1 else 45
            assert round(properties[12, "outp", "volm"] * 100) == expected_output
            expected_input = {
                "switched": ("mic-b", 55, False), "disappeared": (None, None, None),
            }.get(mic_change if cycle == 2 else "none", ("mic-a", 40, False))
            assert (audio_refresh.pending() is not None) == (cycle == 2)
            sent_at = len(traffic)
            hardware_heartbeat()
            assert traffic[sent_at:] == ["heartbeat"]
            # A missing default mic is stable and clears the refresh on this heartbeat.
            assert audio_refresh.pending() is None
            refreshed = sampler.cached_volume
            hardware_heartbeat()
            assert sampler.cached_volume is refreshed
            for shown in (refreshed, displayed_volume()):
                assert (shown["input_device_id"], shown["input_percent"], shown["input_muted"]) == expected_input
                assert shown["percent"] == expected_output
            assert properties[12, "inpt", "mute"] == int(cycle == 2 and mic_change in ("switched", "disappeared"))

    assert mic_commands == [False, True, False, True]
    assert native_writes.count(("outp", "volm")) == 3
    assert native_writes.count(("inpt", "mute")) == (4 if mic_change == "none" else 3)


@pytest.mark.parametrize("field, observed, expected_status", [
    ("percent", 36, "restored"), ("percent", 44, "failed"), ("muted", True, "failed"),
])
def test_restore_checks_observed_values(tmp_path, field, observed, expected_status):
    action = step("volume", step=9) if field == "percent" else step("mute")
    _, _, actions, _, activate = setup(tmp_path, [action])
    assert activate("work")["enter_error"] is None
    actions.media.scene_audio.side_effect = None
    actions.media.scene_audio.return_value = observed
    row, = activate("home")["restore"]
    assert row["status"] == expected_status
    if expected_status == "failed":
        assert row["detail"] == "readback_mismatch"


@pytest.mark.parametrize("paused,resumed,expected", [
    ("paused", "playing", "restored"), ("paused", "paused", "failed"), ("playing", "playing", None),
])
def test_remote_media_receipts_verify_pause_and_resume(tmp_path, paused, resumed, expected):
    _, _, agents, heartbeat, _, _, activate = remote_setup(tmp_path, [step("media", action="toggle")])
    enqueue = agents.enqueue

    def deliver(target, cmd, **kwargs):
        receipt = enqueue(target, cmd, **kwargs)
        delivered, = agents.heartbeat(target, heartbeat)["commands"]
        if isinstance(cmd, ReadSceneCommand):
            observed = "playing"
        elif cmd.payload.value == "paused":
            assert cmd.payload.expected.value == "playing"
            observed = paused
        else:
            assert cmd.payload.expected.value == "paused"
            observed = resumed
        acknowledge(agents, delivered, ok=True, value={"identity": "music/track", "value": observed})
        return receipt

    agents.enqueue = deliver
    entered = activate("work")
    if expected is None:
        assert entered["enter_error"] == {"step": 0, "detail": "readback_mismatch"}
        assert not activate("home")["restore"]
    else:
        assert entered["enter_error"] is None
        row, = activate("home")["restore"]
        assert row["status"] == expected
        if expected == "failed":
            assert row["detail"] == "readback_mismatch"


def test_unconfirmed_pause_keeps_undo_and_unconfirmed_restore_fails_with_detail(tmp_path):
    _, _, agents, heartbeat, _, _, activate = remote_setup(tmp_path, [step("media", action="toggle")])
    enqueue = agents.enqueue
    writes = []

    def deliver(target, cmd, **kwargs):
        receipt = enqueue(target, cmd, **kwargs)
        delivered, = agents.heartbeat(target, heartbeat)["commands"]
        if isinstance(cmd, ReadSceneCommand):
            acknowledge(agents, delivered, ok=True, value={"identity": "music/track", "value": "playing"})
        else:
            assert delivered["scene_unconfirmed_receipt"] is True
            writes.append((cmd.payload.expected.value, cmd.payload.value))
            acknowledge(agents, delivered, ok=False, code="unconfirmed")
        return receipt

    agents.enqueue = deliver
    assert activate("work")["enter_error"]["detail"] == "unconfirmed"
    restored, = activate("home")["restore"]
    assert restored["status"] == "failed" and restored["detail"] == "unconfirmed"
    assert restored["command_id"]
    assert writes == [("playing", "paused"), ("paused", "playing")]


@pytest.mark.parametrize("restored, status", [({"1": 21, "2": 79}, "restored"), ({"1": 23, "2": 77}, "failed")])
def test_remote_stereo_restore_checks_each_channel(tmp_path, restored, status):
    _, _, agents, heartbeat, _, _, activate = remote_setup(tmp_path, [step("volume", step=10)])
    original, applied = {"1": 20, "2": 80}, {"1": 60, "2": 60}
    enqueue = agents.enqueue

    def deliver(target, cmd, **kwargs):
        receipt = enqueue(target, cmd, **kwargs)
        delivered, = agents.heartbeat(target, heartbeat)["commands"]
        if isinstance(cmd, ReadSceneCommand):
            observed = original
        elif delivered["scene_generation"] == 1:
            assert cmd.payload.expected.value == original and cmd.payload.value == 60
            observed = applied
        else:
            assert cmd.payload.expected.value == applied and cmd.payload.value == original
            observed = restored
        acknowledge(agents, delivered, ok=True, value={"identity": "coreaudio:12", "value": observed})
        return receipt

    agents.enqueue = deliver
    assert activate("work")["enter_error"] is None
    row, = activate("home")["restore"]
    assert row["status"] == status
    if status == "failed":
        assert row["detail"] == "readback_mismatch"
    assert agents.list()[0]["commands"][-1]["value"] == {"identity": "coreaudio:12", "value": 50}


@pytest.mark.parametrize("applied, message", [
    ({"1": 60, "2": 80}, ""),
    ({"1": 60, "2": 60}, "partial_audio_write"),
])
def test_remote_partial_stereo_entry_fails_and_retains_undo(tmp_path, applied, message):
    _, _, agents, heartbeat, _, _, activate = remote_setup(tmp_path, [step("volume", step=10), step("volume", step=5)])
    original = {"1": 20, "2": 80}
    enqueue = agents.enqueue

    def deliver(target, cmd, **kwargs):
        receipt = enqueue(target, cmd, **kwargs)
        delivered, = agents.heartbeat(target, heartbeat)["commands"]
        detail = ""
        if isinstance(cmd, ReadSceneCommand):
            observed = original
        elif delivered["scene_generation"] == 1:
            assert cmd.payload.expected.value == original and cmd.payload.value == 60
            observed, detail = applied, message
        else:
            assert cmd.payload.expected.value == applied and cmd.payload.value == original
            observed = original
        acknowledge(agents, delivered, ok=True, message=detail, value={"identity": "coreaudio:12", "value": observed})
        return receipt

    agents.enqueue = deliver
    result = activate("work")
    assert result["enter_error"] == {"step": 0, "detail": "readback_mismatch"}
    row, = activate("home")["restore"]
    assert row["status"] == "restored"


def test_scene_rejects_noncomputer_agent(tmp_path):
    _, client, actions, _, _ = setup(tmp_path, [])
    actions.target = lambda _: ("ios", {})
    response = client.post("/api/deck/scene/activate", json={"target": "ipad", "scene": "work", "revision": 1,
                                                             "expected_generation": "a" * 32})
    assert response.status_code == 409


@pytest.mark.parametrize("before,after,user_track,identified,restores", [
    ("playing", "paused", False, True, True), ("paused", "playing", False, True, False),
    ("playing", "paused", True, True, False), ("playing", "paused", False, False, False),
])
def test_only_resume_same_previously_playing_track(tmp_path, before, after, user_track, identified, restores):
    _, _, actions, _, activate = setup(tmp_path, [step("media", action="toggle")])
    track = {"session_id": "a"*32, "track_id": "b"*64 if identified else None, "status": before}
    actions.media.state = AsyncMock(return_value={"sessions": [track], "current_session_id": track["session_id"]})
    async def act(_, change):
        if change.track_id != track["track_id"] or change.expected != track["status"]:
            return False
        track["status"] = change.value
        return True
    actions.media.scene_media = act
    assert activate("work")["enter_error"] is None and track["status"] == after
    if user_track:
        track["track_id"] = "c"*64
    report = activate("home")["restore"]
    assert any(r["status"] == "restored" for r in report) == restores


def test_concurrent_switches_and_edits(tmp_path):
    app, _, actions, _, _ = setup(tmp_path, [step("app", app_id="a" * 64)])
    async def check():
        entered, release = asyncio.Event(), asyncio.Event()
        async def wait(*_):
            entered.set()
            await release.wait()
            return {}
        actions.invoke = AsyncMock(side_effect=wait)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            generation = (await client.get("/api/deck/scene/active")).json()["generation"]
            async def post(scene):
                return await client.post("/api/deck/scene/activate", json={"scene": scene, "revision": 1,
                                                                         "expected_generation": generation})
            first = asyncio.create_task(post("work"))
            await asyncio.wait_for(entered.wait(), 2)
            duplicate = asyncio.create_task(post("work"))
            assert (await post("home")).status_code == 409
            loaded = (await client.get("/api/deck")).json()
            assert (await client.put("/api/deck", json={"revision": 1, "layout": loaded["layout"]})).status_code == 409
            release.set()
            assert not (await first).json()["noop"] and (await duplicate).json()["noop"]
            assert actions.invoke.await_count == 1
    asyncio.run(check())


def test_on_enter_validates_macro_bounds_and_old_layout_defaults(tmp_path):
    _, client, actions, _, _ = setup(tmp_path, [])
    scene = {"id": "work", "title": "Work"}
    validate = lambda s: client.post("/api/deck/validate", json={"scenes": [s]})
    legacy = validate(scene).json()["scenes"][0]
    assert legacy["on_enter"] == [] and legacy["restore_on_leave"] is False
    for steps in [[step("mute")] * 9, [{**step("mute"), "delay_ms": 2501}] * 4, [step("power", mode="!")],
                  [step("screenshot")], [step("preset", preset="region_screenshot")], [step("clipboard")],
                  [step("focus")], [step("open_url", url="https://example.org")]]:
        assert validate({**scene, "on_enter": steps}).status_code == 422
    actions.settings_now = lambda: SimpleNamespace(launchers=[SimpleNamespace(id="link", kind="url")])
    linked = {**scene, "on_enter": [step("launcher", id="link")]}
    assert validate(linked).status_code == 422
    assert client.put("/api/deck", json={"revision": 1, "layout": {"scenes": [linked]}}).status_code == 422
    generation = client.get("/api/deck/scene/active").json()["generation"]
    body = {"revision": 1, "scene": "work", "expected_generation": generation, "clipboard": "test"}
    assert client.post("/api/deck/scene/activate", json=body).status_code == 422


def test_active_query_stale_activation_and_indexed_continuations(tmp_path):
    _, client, actions, _, _ = setup(tmp_path, [])
    saved = client.get("/api/deck").json()
    saved["layout"]["scenes"][0]["tiles"] = [{"steps": [step("screenshot"), step("mute")]}]
    assert client.put("/api/deck", json={"revision": 1, "layout": saved["layout"]}).is_success
    initial = client.get("/api/deck/scene/active").json()
    assert initial["scene"] is None and initial["pending"] is None
    body = {"scene": "work", "revision": 2, "expected_generation": initial["generation"]}
    entered = client.post("/api/deck/scene/activate", json=body).json()
    assert entered["generation"] != initial["generation"]
    tile = {"scene": "work", "slot": 0, "step": 0, "revision": 2, "generation": entered["generation"]}
    start = client.post("/api/deck/run", json=tile).json()
    assert start["generation"] != entered["generation"]
    stale = client.post("/api/deck/scene/activate", json=body)
    assert (stale.status_code, stale.json()) == (409, {"detail": "stale"})
    noop = client.post("/api/deck/scene/activate", json={**body, "expected_generation": entered["generation"]}).json()
    assert noop["noop"] and noop["generation"] == entered["generation"]
    continuation = {**tile, "step": 1, "generation": start["generation"]}
    assert client.post("/api/deck/run", json=continuation).json()["generation"] == start["generation"]
    assert client.post("/api/deck/scene/activate", json={**body, "scene": "home",
                                                        "expected_generation": entered["generation"]}).is_success
    assert client.get("/api/deck/scene/active").json()["scene"] == "home"
    for payload in (tile, continuation):
        stale = client.post("/api/deck/run", json=payload)
        assert (stale.status_code, stale.json()) == (409, {"detail": "stale"})
    assert [call.args[0].id for call in actions.invoke.await_args_list] == ["screenshot", "mute"]


def test_activation_and_tile_runs_share_rate_limit_without_charging_noops(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.deck.monotonic", lambda: 100)
    _, client, actions, _, _ = setup(tmp_path, [step("app", app_id="a" * 64)])
    saved = client.get("/api/deck").json()
    saved["layout"]["scenes"][1]["on_enter"] = [step("app", app_id="b" * 64)]
    saved["layout"]["scenes"][0]["tiles"] = [{"steps": [step("mute")]}]
    assert client.put("/api/deck", json={"revision": 1, "layout": saved["layout"]}).is_success
    generation = client.get("/api/deck/scene/active").json()["generation"]
    for i in range(60):
        scene = "home" if i % 2 else "work"
        body = {"revision": 2, "scene": scene, "expected_generation": generation}
        generation = client.post("/api/deck/scene/activate", json=body).json()["generation"]
        assert client.post("/api/deck/scene/activate", json={**body, "expected_generation": generation}).json()["noop"]
    assert client.post("/api/deck/scene/activate", json={"revision": 2, "scene": "work",
                                                        "expected_generation": generation}).status_code == 429
    assert client.post("/api/deck/run", json={"scene": "work", "slot": 0, "revision": 2, "generation": generation}).status_code == 429
    assert actions.invoke.await_count == 60


@pytest.mark.parametrize("receipt", ["lost", "late_active", "late_left", "undelivered"])
def test_agent_receipt_timeout_releases_target_and_reconciles_only_active_scene(tmp_path, monkeypatch, receipt):
    app, _, agents, heartbeat, _, _, _ = remote_setup(tmp_path, [step("volume", step=8), step("mute")])
    monkeypatch.setattr("backend.deck.SCENE_TRANSITION_TIMEOUT", .3)
    monkeypatch.setattr("backend.deck_scenes.SCENE_PENDING_AFTER", .04)
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            active_route = "/api/deck/scene/active?target=mac"
            generation = (await client.get(active_route)).json()["generation"]
            body = {"scene": "work", "target": "mac", "revision": 1, "expected_generation": generation}
            request = asyncio.create_task(client.post("/api/deck/scene/activate", json=body))
            read = await next_command(agents, heartbeat)
            acknowledge(agents, read, ok=True, value=SceneReading(identity="coreaudio:12", value=35))
            write = None if receipt == "undelivered" else await next_command(agents, heartbeat)
            pending = await request
            assert pending.status_code == 202
            identifier = pending.json()["command_id"]
            if write is not None:
                assert identifier == write["id"] and write["action"] == "scene_write"
            assert (await client.get(active_route)).json()["pending"]["command_id"] == identifier
            assert (await client.post("/api/deck/scene/activate", json={**body, "scene": "home"})).status_code == 409
            async with asyncio.timeout(2):
                while (current := (await client.get(active_route)).json())["pending"]:
                    await asyncio.sleep(.005)
            assert current["scene"] == "work" and current["pending"] is None
            assert current["enter_error"] == {"step": 0, "detail": "timeout" if write is None else "unknown",
                                              "command_id": identifier}
            assert agents.heartbeat("mac", heartbeat)["commands"] == []
            observed = SceneReading(identity="coreaudio:12", value=44)
            if receipt == "late_active":
                acknowledge(agents, write, ok=True, value=observed)
                acknowledge(agents, write, ok=True, value=observed)
                await asyncio.sleep(0)
            home = asyncio.create_task(client.post("/api/deck/scene/activate", json={
                **body, "scene": "home", "expected_generation": current["generation"]}))
            if receipt == "late_active":
                undo = await next_command(agents, heartbeat)
                assert undo["scene_generation"] > write["scene_generation"]
                assert undo["payload"]["expected"]["value"] == 44 and undo["payload"]["value"] == 35
                acknowledge(agents, undo, ok=True, value=SceneReading(identity="coreaudio:12", value=35))
                assert (await home).json()["restore"] == [{"field": "percent", "app": None, "status": "restored"}]
            else:
                assert (await home).json()["restore"] == []
            if receipt == "late_left":
                acknowledge(agents, write, ok=True, value=observed)
                await asyncio.sleep(0)
            assert agents.heartbeat("mac", heartbeat)["commands"] == []
            assert UUID(identifier) not in agents.devices["mac"].commands

    asyncio.run(check())


def test_scene_cold_launch_skips_slow_icon_sync_and_waits_for_receipts(tmp_path, monkeypatch):
    app_id = "a" * 64
    app, _, agents, heartbeat, inventory, _, _ = remote_setup(
        tmp_path, [step("app", app_id=app_id), step("hotkey", shortcut="Cmd+A"), step("desktop", action="lock")],
        "apps", "app_launch", "deck_keyboard")
    icon_scan_entered, release_icons = Event(), Event()
    open_app = Mock()
    monkeypatch.setattr(mac_apps, "native", open_app)
    monkeypatch.setattr(mac_apps, "scan_apps", lambda: [SimpleNamespace(id=app_id, bundle_id="org.vitals.Studio")])
    monkeypatch.setattr(native_bridge, "adapter", lambda: SimpleNamespace(launch_app=mac_apps.launch_app))

    async def slow_icon_inventory(_):
        await asyncio.to_thread(slow_icon_scan)

    def slow_icon_scan():
        icon_scan_entered.set()
        assert release_icons.wait(5)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            inventory.refreshing["mac"] = refresh = asyncio.create_task(slow_icon_inventory("mac"))
            try:
                assert await asyncio.to_thread(icon_scan_entered.wait, 2)
                await transition(client, refresh)
            finally:
                release_icons.set()
                await refresh

    async def transition(client, refresh):
        current = (await client.get("/api/deck/scene/active?target=mac")).json()
        activation = asyncio.create_task(client.post("/api/deck/scene/activate", json={
            "target": "mac", "scene": "work", "revision": 1, "expected_generation": current["generation"]}))
        generations = []
        for action in ("app_launch", "deck_keyboard", "lock"):
            command = await next_command(agents, heartbeat)
            assert command["action"] == action and not refresh.done()
            assert agents.heartbeat("mac", heartbeat)["commands"] == [] and not activation.done()
            generations.append(command["scene_generation"])
            if action == "app_launch":
                native_bridge.dispatch(action, command["payload"], None, None, command["id"], check_fresh=lambda: None)
                open_app.assert_called_once_with("/usr/bin/open", "-b", "org.vitals.Studio")
            acknowledge(agents, command, ok=True)
        assert len(set(generations)) == 1
        assert (await activation).json()["results"] == [{}, {}, {}]

    asyncio.run(check())


def test_scene_clock_is_advertised_and_deadline_is_fixed_at_issue(tmp_path, monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr("backend.agents.monotonic", clock)
    wall = Mock(return_value=2_000_000_000)
    monkeypatch.setattr("backend.agents.time", wall)
    store = Scratchpad(tmp_path)
    store.initialize()
    registry = AgentRegistry(store.connect)
    assert AgentRegistry().scene_epoch != registry.scene_epoch
    app = FastAPI()
    auth = require_agent_token(Settings(agents={"token": "scene-pairing-key"}).agents)
    app.include_router(agents_router(registry, auth))
    heartbeat = Heartbeat(name="Mac", os="macos", timestamp=datetime.now(timezone.utc),
                          capabilities=[SCENE_COMMAND_CAPABILITY, "scene_control_v2"])

    async def finite_stream(device_id, token_hash):
        assert device_id == "mac" and token_hash == registry.enrollments["mac"].token_hash
        yield b": connected\n\n"

    monkeypatch.setattr(registry, "stream", finite_stream)
    with TestClient(app) as client:
        route = "/api/agents/mac"
        enrolled = client.post(route + "/enroll", headers={"Authorization": "Bearer scene-pairing-key"},
                               json={"kind": "agent", "name": "Mac"})
        client.headers["Authorization"] = "Bearer " + enrolled.raise_for_status().json()["device_token"]
        body = heartbeat.model_dump(mode="json")
        first = client.post(route + "/heartbeat", json=body)
        assert first.json() == {"commands": []}
        assert first.headers["X-Vitals-Scene-Epoch"] == registry.scene_epoch
        hub_time = int(first.headers["X-Vitals-Hub-Time-Ms"])
        scene = SceneDispatch(registry.scene_epoch, 1, 115)
        command = ReadSceneCommand(payload={"field": "percent"})
        registry.enqueue("mac", command, scene=scene)
        clock.return_value += 4
        wall.return_value -= 3600
        elapsed = client.post(route + "/heartbeat", json=body)
        delivered, = elapsed.json()["commands"]
        assert delivered["scene_deadline_ms"] == hub_time + 6000
        assert delivered["scene_epoch"] == elapsed.headers["X-Vitals-Scene-Epoch"]
        assert int(elapsed.headers["X-Vitals-Hub-Time-Ms"]) == hub_time + 4000
        stream = client.get(route + "/commands/stream")
        assert stream.headers["X-Vitals-Scene-Epoch"] == registry.scene_epoch
        assert int(stream.headers["X-Vitals-Hub-Time-Ms"]) == hub_time + 4000
        registry.enqueue("mac", command, scene=scene)
        clock.return_value += 6
        assert client.post(route + "/heartbeat", json=body).json() == {"commands": []}


@pytest.mark.parametrize("code", ["expired", "stale"])
def test_scene_restore_maps_agent_rejection_to_failed(tmp_path, code):
    _, _, agents, heartbeat, _, _, activate = remote_setup(tmp_path, [step("volume", step=8)])
    enqueue = agents.enqueue

    def deliver(target, command, **kwargs):
        receipt = enqueue(target, command, **kwargs)
        delivered, = agents.heartbeat(target, heartbeat)["commands"]
        if delivered["scene_generation"] == 1:
            acknowledge(agents, delivered, ok=True, value=SceneReading(
                identity="coreaudio:12", value=35 if isinstance(command, ReadSceneCommand) else 43))
        else:
            acknowledge(agents, delivered, ok=False, code=code)
        return receipt

    agents.enqueue = deliver
    assert activate("work")["enter_error"] is None
    row, = activate("home")["restore"]
    assert row["status"] == "failed" and row["detail"] == code and row["command_id"]
