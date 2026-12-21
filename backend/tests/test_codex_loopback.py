import os
from pathlib import Path
import socket
import sys
from threading import get_ident
from types import SimpleNamespace

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
import psutil
import pytest
from starlette.websockets import WebSocketDisconnect

from backend import codex_access as access, codex_loopback as guard, main
from backend.codex_client import spawn
from backend.host_session import HostSessions, PROOF_HEADER


@pytest.fixture
def network(monkeypatch):
    settings = SimpleNamespace(enabled=True)
    manager = SimpleNamespace(config=settings, hub=SimpleNamespace(windows_host=True), tasks={})
    app = FastAPI()
    app.state.host_sessions = HostSessions()
    result = SimpleNamespace(allowed=True, checks=[], settings=settings)

    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PATCH", "DELETE"])
    async def ok():
        return True

    @app.websocket("/ws/metrics")
    async def websocket(ws: WebSocket):
        await ws.accept()
        await ws.close()

    def resolve(peer, local, proxied):
        result.proxied = proxied
        result.checks.append((peer, local, get_ident()))
        return result.allowed

    def middleware(app):
        layer = main.PrivateNetwork(app, codex=manager)
        layer.loopback = SimpleNamespace(resolve=resolve)
        layer.ingress_expires = float("inf")
        layer.ingress = {"logged_in": True, "serve_enabled": True, "dns_name": "pc.example.ts.net"}
        return layer

    monkeypatch.setattr(main, "tailnet_dnsname", lambda: "pc.example.ts.net")
    app.add_middleware(middleware)
    with TestClient(app, base_url="http://127.0.0.1:3993", client=("127.0.0.1", 50100)) as client:
        result.client = client
        result.sessions = app.state.host_sessions
        result.loop_thread = client.portal.call(get_ident)
        yield result


def test_direct_session_proxy_and_disabled(network):
    c = network.client
    network.allowed = False
    for path in ("/api/deck", "/api/control", "/api/launchers", "/api/clipboard", "/api/ai", "/api/host/session"):
        assert c.post(path).status_code == 403
    assert c.get("/api/setup/status").status_code == 403
    assert c.get("/assets/app.js").status_code == 403
    assert all(t != network.loop_thread for _, _, t in network.checks)
    session = network.sessions.redeem(network.sessions.issue(), None)
    c.cookies["vitals_host_3993"] = session
    assert c.post("/api/control").status_code == 403
    network.checks.clear()
    c.headers[PROOF_HEADER] = network.sessions.origin_proof(session, 3993)
    assert c.post("/api/control").status_code == 200 and not network.checks
    proxy = {"host": "pc.example.ts.net", "x-forwarded-for": "100.80.1.2", "x-forwarded-proto": "https"}
    assert c.post("/api/control", headers=proxy).status_code == 403
    network.allowed = True
    assert c.post("/api/control", headers=proxy).status_code == 200
    assert network.proxied
    del c.headers[PROOF_HEADER]
    assert c.post("/api/control").status_code == 200
    assert not network.proxied
    # Relative WS URLs in TestClient default to the untrusted host "testserver".
    ws = "ws://127.0.0.1:3993/ws/metrics"
    with c.websocket_connect(ws):
        pass
    network.allowed = False
    with pytest.raises(WebSocketDisconnect) as error:
        with c.websocket_connect(ws, headers=proxy):
            pytest.fail("sandboxed proxy upgrade")
    assert error.value.code == 1008
    network.settings.enabled = False
    network.checks.clear()
    network.allowed = False
    assert c.post("/api/control").status_code == 200 and not network.checks


@pytest.mark.parametrize("verdict", [False, None])
def test_unknown_and_sandboxed_ws(network, verdict):
    network.allowed = verdict
    with pytest.raises(WebSocketDisconnect) as error:
        with network.client.websocket_connect("ws://127.0.0.1:3993/ws/metrics"):
            pytest.fail("untrusted upgrade")
    assert error.value.code == 1008


def test_unknown_is_limited_to_bootstrap(network):
    network.allowed = None
    for path in ("/", "/assets/app.js", "/icon.svg", "/api/setup/status"):
        assert network.client.get(path).status_code == 200
        assert network.client.head(path).status_code == 200
        assert network.client.post(path).status_code == 403
    for method in ("GET", "HEAD", "PATCH", "DELETE"):
        assert network.client.request(method, "/api/ai-tasks").status_code == 403


def test_token_rules_and_browser_locations(monkeypatch, tmp_path):
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "programs"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert guard.permitted(True, False, False, None)
    assert guard.permitted(False, True, False, None)
    assert not guard.permitted(False, False, False, None)
    assert not guard.permitted(False, True, True, None)
    assert not guard.permitted(True, False, True, tmp_path / "programs/python.exe")
    assert not guard.permitted(True, False, True, tmp_path / "local/Temp/chrome.exe")
    assert guard.permitted(True, False, True, tmp_path / "local/Google/Chrome/Application/chrome.exe")
    for name in guard.BROWSERS:
        image = tmp_path / "programs" / name
        assert guard.permitted(True, False, True, image)
        assert not guard.permitted(False, False, True, image)


@pytest.mark.skipif(os.name != "nt", reason="Windows process handles")
def test_windows_tcp_owner_token_and_connection_cache(monkeypatch):
    peers = guard.LoopbackPeers()
    client, hub = socket.socketpair(socket.AF_INET)
    with client, hub:
        peer, local = hub.getpeername(), hub.getsockname()
        assert peers.resolve(peer, local) in (True, False)
        assert len(peers.cache) == 1
        key, verdict = next(iter(peers.cache.items()))
        assert key[:3] == (peer, local, os.getpid())
        monkeypatch.setattr(guard, "token_allowed", lambda *_: not verdict)
        assert peers.resolve(peer, local) == verdict
        monkeypatch.setattr(guard, "created", lambda *_: key[-1] + 1)
        assert peers.resolve(peer, local) != verdict
    assert peers.resolve(peer, local) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_job_membership_overrides_even_a_trusted_token(monkeypatch):
    child, job = spawn([sys.executable, "-c", "import time; time.sleep(30)"], Path(sys.executable).parent)
    try:
        monkeypatch.setattr(access, "connection_pid", lambda *_: child.pid)
        monkeypatch.setattr(guard, "token_allowed", lambda *_: True)
        assert guard.LoopbackPeers().resolve(("127.0.0.1", 50000), ("127.0.0.1", 3993)) is False
    finally:
        job.close()
        child.wait(2)
        child.stdin.close()
        child.stdout.close()


PEER, LOCAL = ("127.0.0.1", 50001), ("127.0.0.1", 3993)


@pytest.fixture
def service(monkeypatch, tmp_path):
    root = tmp_path / "Program Files"
    root.mkdir()
    client = root / "tailscale.exe"
    client.touch()
    image = root / "tailscaled.exe"
    image.touch()
    state = SimpleNamespace(client=client, image=image, pid=10, account="LocalSystem", status="running",
                            command=f'"{image}" --service', parent=10, child_image=image, daemon_image=image,
                            starts={10: 4, 11: 4.5}, owner=11)
    svc = SimpleNamespace(pid=lambda: state.pid, username=lambda: state.account, status=lambda: state.status,
                          binpath=lambda: state.command)

    def process(pid):
        created = state.starts[pid]
        return SimpleNamespace(ppid=lambda: state.parent, create_time=lambda: created,
                               exe=lambda: state.daemon_image if pid == 10 else state.child_image)

    monkeypatch.setenv("ProgramFiles", str(root))
    monkeypatch.setattr(access.setup_api, "tailscale_candidates", lambda: [state.client])
    monkeypatch.setattr(access, "psutil", SimpleNamespace(
        win_service_get=lambda name: {"Tailscale": svc}[name], Process=process, Error=psutil.Error))
    monkeypatch.setattr(access, "connection_pid", lambda *_: state.owner)
    return state


def test_running_service_and_direct_child_only(service, monkeypatch):
    peers = guard.LoopbackPeers()
    monkeypatch.setattr(guard, "process_handle", lambda *_: pytest.fail("opened SYSTEM process"))
    for owner in (10, 11):
        service.owner = owner
        assert access.tailscale_peer(PEER, LOCAL, owner)
        assert peers.resolve(PEER, LOCAL, proxied=True)
    service.starts[11] = service.starts[10]
    assert access.tailscale_peer(PEER, LOCAL, 11)
    service.parent = 42  # User launched the genuine daemon.
    assert not access.tailscale_peer(PEER, LOCAL, 11)
    assert not peers.cache


@pytest.mark.parametrize("invalid", [
    "stopped", "account", "no_pid", "binpath", "daemon", "child", "older", "wrong_cli",
    "outside", "owner_changed", "child_reused", "service_reused", "restarted", "unreadable",
])
def test_service_proof_fails_closed(service, invalid, monkeypatch, tmp_path):
    other = tmp_path / "tailscaled.exe"
    if invalid == "stopped":
        service.status = "stopped"
    elif invalid == "account":
        service.account = "LocalService"
    elif invalid == "no_pid":
        service.pid = None
    elif invalid == "binpath":
        service.command = f'"{other}" "{service.image}"'
    elif invalid == "daemon":
        service.daemon_image = other
    elif invalid == "child":
        service.child_image = other
    elif invalid == "older":
        service.starts[11] = 3
    elif invalid == "wrong_cli":
        service.client = service.image
    elif invalid == "outside":
        service.client = tmp_path / "tailscale.exe"
        service.client.touch()
        service.command = str(other)
        service.daemon_image = service.child_image = other
    elif invalid == "owner_changed":
        service.owner = 12
    elif invalid in ("child_reused", "service_reused"):
        def reuse(peer, local):
            assert (peer, local) == (PEER, LOCAL)
            service.starts[11 if invalid == "child_reused" else 10] += 1
            return 11
        monkeypatch.setattr(access, "connection_pid", reuse)
    elif invalid == "restarted":
        pids = iter([10, 12])
        access.psutil.win_service_get("Tailscale").pid = lambda: next(pids)
    elif invalid == "unreadable":
        def denied(_):
            raise psutil.AccessDenied()
        monkeypatch.setattr(access.psutil, "Process", denied)
    assert not access.tailscale_peer(PEER, LOCAL, 11)


@pytest.mark.skipif(os.name != "nt", reason="Windows process handles")
def test_unreadable_owner_only_gets_service_exception_for_proxy(service, monkeypatch):
    def denied(*_):
        raise PermissionError
    monkeypatch.setattr(guard, "process_handle", denied)
    peers = guard.LoopbackPeers()
    assert peers.resolve(PEER, LOCAL, True)
    assert peers.resolve(PEER, LOCAL) is None
    service.parent = 42
    assert peers.resolve(PEER, LOCAL, True) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows service manager")
def test_installed_tailscale_peers_without_openprocess(monkeypatch):
    try:
        service = psutil.win_service_get("Tailscale")
    except psutil.NoSuchProcess:
        pytest.skip("Tailscale is not installed")
    pid = service.pid()
    assert pid and service.status() == "running"
    children = [child.pid for child in psutil.Process(pid).children() if child.name().lower() == "tailscaled.exe"]
    assert children
    # Substitute only the TCP table. Both authorization paths use real service
    # and process metadata, even when opening a process would be denied.
    monkeypatch.setattr(guard.ctypes, "WinDLL", lambda *_a, **_kw: pytest.fail("unexpected Win32 handle lookup"))
    peers = guard.LoopbackPeers()
    for owner in [pid, *children, os.getpid()]:
        monkeypatch.setattr(access, "connection_pid", lambda *_: owner)
        assert access.serve_peer(PEER, LOCAL) == (owner != os.getpid())
        if owner != os.getpid():
            assert peers.resolve(PEER, LOCAL, proxied=True)
