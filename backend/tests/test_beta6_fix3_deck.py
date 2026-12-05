from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import deck


@pytest.fixture
def setup(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(deck, "monotonic", lambda: clock[0])
    key = {"steps": [{"action": {"id": "screenshot"}}]}
    macro = {"steps": key["steps"] * 3}
    layout = deck.Layout.model_validate({"scenes": [
        {"id": "work", "title": "Work", "tiles": [macro, key]},
    ]})
    store, actions = Mock(), Mock()
    store.read.return_value = {"revision": 1, "source": "hub", "layout": layout}
    actions.target.return_value = ("windows", None)
    actions.invoke = AsyncMock(return_value={})
    app = FastAPI()
    app.state.media_client = None
    app.include_router(deck.deck_router(store, actions))
    return TestClient(app, client=("127.0.0.1", 1000)), TestClient(app, client=("127.0.0.2", 1000)), actions, clock


def run(client, **fields):
    if not fields.get("step") and "generation" not in fields:
        fields["generation"] = client.get("/api/deck/scene/active", params={"target": fields.get("target", "hub")}).json()["generation"]
    return client.post("/api/deck/run", json={"scene": "work", "revision": 1, "slot": 0, **fields})


def cancel(client, grant):
    return client.post("/api/deck/run/cancel", json={"target": "hub", "generation": grant})


def assert_busy(response):
    assert (response.status_code, response.json()) == (409, {"detail": "busy"})


def test_launcher_navigation_revalidates_generation_and_revision(monkeypatch, setup):
    client, _, actions, _ = setup
    actions.settings_now.return_value.launchers = []
    tile = deck.Tile(steps=[{"action": {"id": "launcher", "params": {"id": "site"}}}])
    monkeypatch.setattr(deck.Layout, "tile", lambda *args: tile)
    generation = client.get("/api/deck/scene/active").json()["generation"]
    params = dict(target="hub", revision=1, scene="work", slot=0, generation_token=generation)
    path = "/api/deck/launchers/site/open"
    redirect = client.get(path, params=params, follow_redirects=False)
    assert redirect.is_redirect and redirect.headers["location"] == "/api/control/launchers/site/open"
    assert client.get(path, params={**params, "revision": 0}).status_code == 409
    assert client.post("/api/deck/scene/activate", json={
        "scene": "work", "revision": 1, "expected_generation": generation,
    }).is_success
    rejected = client.get(path, params=params, follow_redirects=False)
    assert rejected.status_code == 409 and "location" not in rejected.headers


def test_only_the_owner_can_continue_and_final_step_releases_target(setup):
    owner, other, actions, _ = setup
    grant = run(owner, step=0).json()["generation"]
    assert_busy(run(other, slot=1))
    assert_busy(run(owner, step=0))
    assert_busy(run(other, step=1, generation=grant))
    assert cancel(other, grant).status_code == 204
    assert_busy(run(other))
    assert run(owner, step=2, generation=grant).status_code == 409
    assert run(owner, slot=1, step=1, generation=grant).status_code == 409
    scene = other.get("/api/deck/scene/active").json()
    switch = other.post("/api/deck/scene/activate", json={
        "scene": "work", "revision": 1, "expected_generation": scene["generation"],
    })
    assert switch.status_code == 409
    assert actions.invoke.await_count == 1
    assert run(other, target="mac", slot=1).json() == {"results": [{}]}
    for index in (1, 2):
        assert run(owner, step=index, generation=grant).json() == {"results": [{}], "generation": grant}
    assert run(other, slot=1).json() == {"results": [{}]}


@pytest.mark.parametrize("fields", [{}, {"step": 0}])
def test_legacy_start_is_rejected_before_dispatch(setup, fields):
    owner, other, actions, _ = setup
    response = run(owner, generation=None, **fields)
    assert response.status_code == 409 and "重新加载" in response.json()["detail"]
    actions.invoke.assert_not_awaited()
    assert run(other, slot=1).is_success


def test_cancellation_during_continuation_cannot_renew_grant(setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    owner, other, actions, _ = setup
    grant = run(owner, step=0).json()["generation"]
    started, release = Event(), Event()
    async def delayed(*args):
        started.set()
        import asyncio
        assert await asyncio.to_thread(release.wait, 3)
        return {}
    actions.invoke.side_effect = delayed
    with ThreadPoolExecutor(1) as pool:
        step = pool.submit(run, owner, step=1, generation=grant)
        try:
            assert started.wait(3)
            assert cancel(owner, grant).status_code == 204
        finally:
            release.set()
        assert step.result().is_success
    assert run(owner, step=2, generation=grant).status_code == 409
    assert run(other, slot=1).is_success


def test_screenshot_continuations_get_a_fresh_idle_timeout_from_each_response(setup):
    owner, _, actions, clock = setup

    async def screenshot(action, *args):
        assert action.id == "screenshot"
        clock[0] += 5
        return {}

    actions.invoke.side_effect = screenshot
    grant = run(owner, step=0).json()["generation"]
    for step, idle_seconds in enumerate((11, 29), start=1):
        clock[0] += idle_seconds
        assert run(owner, step=step, generation=grant).json() == {"results": [{}], "generation": grant}
    assert actions.invoke.await_count == 3


def test_abandoned_run_expires_and_old_grants_cannot_touch_a_new_run(setup):
    owner, other, _, clock = setup
    old = run(owner, step=0).json()["generation"]
    clock[0] += 11
    assert run(owner, step=1, generation=old).is_success
    clock[0] += 29
    assert_busy(run(other, slot=1))
    clock[0] += 2
    assert run(other, slot=1).is_success
    expired = run(owner, step=2, generation=old)
    assert (expired.status_code, expired.json()) == (409, {"detail": "stale"})
    new = run(owner, step=0).json()["generation"]
    assert new != old
    assert run(owner, step=1, generation=old).status_code == 409
    assert cancel(owner, old).status_code == 204
    assert_busy(run(other, slot=1))
    assert cancel(owner, new).status_code == 204
    assert run(other, slot=1).is_success


def test_failed_continuation_releases_target_and_single_step_keys_leave_it_free(setup):
    owner, other, actions, _ = setup
    grant = run(owner, step=0).json()["generation"]
    actions.invoke.side_effect = RuntimeError("failed")
    assert run(owner, step=1, generation=grant).json() == {"detail": "failed"}
    actions.invoke.side_effect = None
    assert run(other, slot=1).json() == {"results": [{}]}
    assert run(owner, slot=1, step=0).json()["results"] == [{}]
    assert run(other, slot=1).json() == {"results": [{}]}
    assert run(owner, step=1, generation=grant).json() == {"detail": "stale"}
