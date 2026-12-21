import asyncio
import ctypes
import os
from pathlib import Path
import socket
import struct
import sys
from threading import get_ident
from types import SimpleNamespace

from fastapi import FastAPI, Request, WebSocket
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

    def resolve(peer, local, proxied, scope=None):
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


@pytest.mark.skipif(os.name != "nt", reason="Windows TCP owner table")
@pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6])
def test_tcp_owner_real_socket_pair(family, monkeypatch):
    monkeypatch.setattr(psutil, "net_connections", lambda **_: pytest.fail("used psutil TCP table"))
    client, hub = socket.socketpair(family)
    with client, hub:
        peer, local = hub.getpeername(), hub.getsockname()
        assert access.connection_pid(peer, local) == os.getpid()
        assert access.connection_pid(peer[:2], local[:2]) == os.getpid()
        if family == socket.AF_INET:
            mapped = [("::ffff:" + ip, port, 0, 0) for ip, port in (peer, local)]
            assert access.connection_pid(*mapped) == os.getpid()
        with pytest.raises(ValueError):
            access.connection_pid(peer, peer)


def test_tcp_row_network_ports_alignment_and_unique_established_owner(monkeypatch):
    # 50001 = 0xc351, 3993 = 0x0f99. The two unused bytes in each DWORD follow the port.
    row = bytes.fromhex("05000000 7f000001 c3510000 7f000001 0f990000 2a000000")
    calls = []

    def query(buf, size, ordered, family, kind, reserved):
        assert (ordered, family, kind, reserved) == (False, socket.AF_INET, 4, 0)
        calls.append(len(buf))
        if len(calls) == 1:
            ctypes.cast(size, ctypes.POINTER(access.wintypes.DWORD))[0] = len(buf) * 2
            return 122
        assert len(buf) >= calls[0] * 2
        buf[:28] = struct.pack("<I", 1) + row
        return 0

    monkeypatch.setattr(access, "_tcp_query", lambda: query)
    table = access._tcp_table(socket.AF_INET)
    pattern = struct.pack("<I", 5) + access._endpoint(PEER) + access._endpoint(LOCAL)
    assert access._row_owner(table, pattern) == 42
    for raw in (row * 2, b"x" + row + bytes(23), bytes(4) + row[4:], row[:-4] + bytes(4),
                row.replace(bytes.fromhex("c351"), bytes.fromhex("51c3"))):
        with pytest.raises(ValueError):
            access._row_owner(struct.pack("<I", len(raw) // len(row)) + raw, pattern)
    with pytest.raises(ValueError):
        access._row_owner(struct.pack("<I", 2) + row, pattern)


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
                            starts={10: 4, 11: 4.5}, owner=11, now=100, opens=[])
    svc = SimpleNamespace(pid=lambda: state.pid, username=lambda: state.account, status=lambda: state.status,
                          binpath=lambda: state.command)

    def process(pid):
        state.opens.append(pid)
        created = state.starts[pid]
        return SimpleNamespace(ppid=lambda: state.parent, create_time=lambda: created,
                               exe=lambda: state.daemon_image if pid == 10 else state.child_image)

    monkeypatch.setenv("ProgramFiles", str(root))
    monkeypatch.setattr(access.setup_api, "tailscale_candidates", lambda: [state.client])
    monkeypatch.setattr(access, "psutil", SimpleNamespace(
        win_service_get=lambda name: {"Tailscale": svc}[name], Process=process, Error=psutil.Error))
    monkeypatch.setattr(access, "connection_pid", lambda *_: state.owner)
    monkeypatch.setattr(access, "_service_proof", None)
    monkeypatch.setattr(access, "time", SimpleNamespace(monotonic=lambda: state.now))
    # A different start time or parent means a different process instance.
    monkeypatch.setattr(access, "_sequences", lambda parent, pid: (
        state.starts[parent], (state.starts[pid], state.parent)))
    return state


def test_service_cache_expires_without_sliding_and_checks_each_stream(service, monkeypatch):
    calls = []

    def lookup(peer, local):
        calls.append((peer, local))
        return service.owner

    monkeypatch.setattr(access, "connection_pid", lookup)
    peers = guard.LoopbackPeers()
    assert peers.resolve(PEER, LOCAL, True)
    service.opens.clear()
    calls.clear()
    service.now += 1.99
    other = ("127.0.0.1", 50002)
    assert peers.resolve(other, LOCAL, True)
    assert calls == [(other, LOCAL)] and not service.opens
    service.now = 102
    assert peers.resolve(other, LOCAL, True)
    assert service.opens
    assert not peers.cache


@pytest.mark.parametrize("change", ["stopped", "service_pid", "owner_pid", "service_reused", "owner_reused"])
def test_warm_service_proof_rejects_changed_process(service, change):
    assert access.tailscale_peer(PEER, LOCAL, 11)
    if change == "stopped":
        service.status = "stopped"
    elif change == "service_pid":
        service.pid = 12
        service.starts[12] = 4
    elif change == "owner_pid":
        service.owner = 12
        service.starts[12] = 4.5
        service.child_image = service.client
    elif change == "service_reused":
        service.starts[10] += 1
    else:
        service.starts[11] += 1
        service.child_image = service.client
    assert not access.tailscale_peer(PEER, LOCAL, service.owner)


def test_service_cache_without_sequence_numbers_checks_creation_times(service, monkeypatch):
    monkeypatch.setattr(access, "_sequences", lambda *_: None)
    assert access.tailscale_peer(PEER, LOCAL, 11)
    service.starts[10] += 1
    assert not access.tailscale_peer(PEER, LOCAL, 11)


def test_only_proven_serve_scope_skips_second_lookup(service, monkeypatch):
    scope = {"type": "http", "client": PEER, "server": LOCAL, "scheme": "http", "method": "GET",
             "vitals.client_ip": "100.80.1.2", "headers": [(b"x-forwarded-for", b"100.80.1.2"),
                                                          (b"vitals.serve_peer", b"true")]}
    other = scope.copy()
    assert guard.LoopbackPeers().resolve(PEER, LOCAL, True, scope)
    calls = []
    monkeypatch.setattr(access, "serve_peer", lambda *args: calls.append(args) or False)
    monkeypatch.setattr(access, "whois", lambda ip, stopped: "node")
    manager = SimpleNamespace(probes=access.Probes(), config=SimpleNamespace(
        devices=[SimpleNamespace(node_id="node", name="Phone")]))
    assert asyncio.run(access.identify(Request(scope), manager))[0].node == "node"
    assert not calls
    assert asyncio.run(access.identify(Request(other), manager))[0] is None
    assert calls == [(PEER, LOCAL)]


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
