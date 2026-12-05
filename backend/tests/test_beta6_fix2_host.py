import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hmac
import secrets

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend import host_session as host, main
from backend.backup import PORTABLE_MARKER
from backend.config import Settings
from backend.tests.host_handshake import request_code


SECRET = "fixture"
CHANNEL = "127.0.0.1,50000/127.0.0.1,3993"


def desktop_proof(client, server):
    return hmac.digest(SECRET.encode(), f"desktop|{server}|{client}".encode(), "sha256").hex()


def browser(app, port=50000):
    return TestClient(app, base_url="http://127.0.0.1:3993", client=("127.0.0.1", port))


def test_direct_handshake_binds_socket_and_rejects_old_header():
    app = FastAPI()
    app.state.host_sessions = host.HostSessions(SECRET)
    app.include_router(host.host_router())
    api = browser(app)
    old = api.post("/api/host/code", headers={"X-Vitals-Host-Secret": SECRET})
    assert old.status_code == 403 and old.json() == host.HOST_ONLY
    client = secrets.token_hex(16)
    for path in ("challenge", "code"):
        denied = api.post(f"/api/host/{path}", headers={"Via": "proxy"}, json={})
        assert denied.status_code == 403 and denied.json() == host.HOST_ONLY
    reply = api.post("/api/host/challenge", json={"client_nonce": client},
                     headers={"Host": "127.0.0.1:9999"})
    assert reply.status_code == 200 and "no-store" in reply.headers["Cache-Control"]
    server = reply.json()["server_nonce"]
    assert server.split("@")[1] == CHANNEL
    assert reply.json()["hub_proof"] == hmac.digest(
        SECRET.encode(), f"hub|{client}|{server}".encode(), "sha256").hex()
    payload = {"client_nonce": client, "server_nonce": server, "desktop_proof": desktop_proof(client, server)}
    assert browser(app, port=50001).post("/api/host/code", json=payload).status_code == 403
    result = api.post("/api/host/code", json=payload)
    assert result.status_code == 200 and "no-store" in result.headers["Cache-Control"]
    assert api.post("/api/host/code", json=payload).status_code == 403
    assert api.post("/api/host/challenge", json={"client_nonce": client}).status_code == 403
    assert api.post("/api/host/session", json=result.json()).status_code == 204
    assert app.state.host_sessions.valid(api.cookies["vitals_host_3993"])


def test_challenge_expiry_capacity_and_single_use(monkeypatch):
    now = 1000
    monkeypatch.setattr(host, "monotonic", lambda: now)
    sessions = host.HostSessions(SECRET)
    for invalid in (None, [], {}, 22, "a" * 31, "A" * 32):
        assert sessions.challenge(invalid, CHANNEL) is None
    clients = [secrets.token_hex(16) for _ in range(host.MAX_CHALLENGES)]
    challenges = [sessions.challenge(client, CHANNEL) for client in clients]
    assert all(challenges)
    first, second, third, fourth = clients[:4]
    server = challenges[0]["server_nonce"]
    assert not sessions.finish(first, server, challenges[0]["hub_proof"], CHANNEL)
    assert not sessions.finish(first, server, desktop_proof(first, server), CHANNEL)
    assert sessions.challenge(secrets.token_hex(16), CHANNEL)
    assert sessions.challenge(first, CHANNEL) is None
    server = challenges[1]["server_nonce"]
    assert not sessions.finish(second, server, desktop_proof(second, server), CHANNEL)
    server = challenges[2]["server_nonce"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: sessions.finish(third, server, desktop_proof(third, server), CHANNEL),
                                range(8)))
    assert sum(results) == 1
    now += 30
    server = challenges[3]["server_nonce"]
    assert not sessions.finish(fourth, server, desktop_proof(fourth, server), CHANNEL)
    assert sessions.challenge(clients[-1], CHANNEL)


def test_full_challenge_table_admits_desktop(monkeypatch):
    monkeypatch.setattr(host, "monotonic", lambda: 1000)
    app = FastAPI()
    app.state.host_sessions = sessions = host.HostSessions(SECRET)
    app.include_router(host.host_router())
    for i in range(1000):
        assert sessions.challenge(f"{i:032x}", CHANNEL)
    assert len(sessions._challenges) == host.MAX_CHALLENGES

    with browser(app, port=50001) as desktop:
        code = request_code(desktop, SECRET)
        assert code.status_code == 200
        assert desktop.post("/api/host/session", json=code.json()).status_code == 204
        assert sessions.valid(desktop.cookies["vitals_host_3993"])


def test_full_table_of_consumed_nonces_admits_fresh_challenge():
    sessions = host.HostSessions(SECRET)
    for i in range(host.MAX_CHALLENGES):
        client = f"{i:032x}"
        server = sessions.challenge(client, CHANNEL)["server_nonce"]
        assert sessions.finish(client, server, desktop_proof(client, server), CHANNEL)
        if i == 0:
            first, original = client, server
    assert sessions.challenge(secrets.token_hex(16), CHANNEL)
    assert sessions.challenge(first, CHANNEL)["server_nonce"] != original
    assert not sessions.finish(first, original, desktop_proof(first, original), CHANNEL)


def staged_app(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "audio_session", nullcontext)
    monkeypatch.setattr(main, "host_identity", lambda: {"platform": "test", "name": "Test"})
    directory = tmp_path / "hub"
    directory.mkdir()
    (directory / "host.secret").write_text("old-launch")
    work = tmp_path / "backups" / "hub"
    pending = work / "pending"
    pending.mkdir(parents=True)
    (pending / PORTABLE_MARKER).touch()
    (pending / "restored").touch()
    return main.create_app(Settings(), directory, config_path=tmp_path / "fixture.json"), directory, work


def test_restored_hub_publishes_under_lock_and_competitor_cannot_rotate_it(tmp_path, monkeypatch):
    app, directory, work = staged_app(tmp_path, monkeypatch)
    monkeypatch.setenv("VITALS_HOST_SECRET", SECRET)

    async def run():
        async with app.router.lifespan_context(app):
            assert (directory / "restored").exists()
            assert (directory / "host.secret").read_text() == SECRET
            assert next(work.glob("previous-*/host.secret")).read_text() == "old-launch"
            other = main.create_app(Settings(port=3994), directory, config_path=tmp_path / "other.json")
            monkeypatch.setenv("VITALS_HOST_SECRET", "other-launch")
            with pytest.raises(RuntimeError, match="Vitals"):
                async with other.router.lifespan_context(other):
                    pytest.fail("competing hub started")
            code = request_code(browser(app), (directory / "host.secret").read_text())
            assert code.status_code == 200

    asyncio.run(run())


def test_failed_restore_initialization_leaves_previous_secret_in_place(tmp_path, monkeypatch):
    app, directory, work = staged_app(tmp_path, monkeypatch)

    def fail(_store):
        raise ValueError("fixture init failure")

    monkeypatch.setattr(main.Scratchpad, "initialize", fail)
    monkeypatch.setenv("VITALS_HOST_SECRET", "never-published")

    async def run():
        with pytest.raises(ValueError, match="fixture init failure"):
            async with app.router.lifespan_context(app):
                pytest.fail("failed initialization served requests")

    asyncio.run(run())
    assert (directory / "host.secret").read_text() == "old-launch"
    assert not list(work.glob("failed-*/host.secret"))
