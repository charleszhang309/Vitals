import asyncio
import socket
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
from threading import Event
import time
import tomllib
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend import codex_access as access, codex_client as rpc, codex_tasks as tasks, main, setup_api
from backend.config import CodexTasksConfig
from backend.tests.hostauth import pair_client
from backend.tests.test_ai_tasks_hub import hub, worker_modules, metrics_socket, next_task_frame, task


API = "/api/codex-tasks"
SETUP = "/api/setup/codex-tasks"
CONFIG = "/api/setup/config"
IP = "100.80.1.2"
DEVICE = {"node_id": "n-1", "name": "Phone"}


def payload(prompt):
    return {"prompt": prompt + " " + "a" * 50 + " prompt-canary", "project_id": "p",
            "client_request_id": str(uuid4()), "access": "write" if prompt == "file" else "read"}


def start(client, prompt):
    response = client.post(API, json=payload(prompt))
    assert response.status_code == 201, response.text
    return API + "/" + response.json()["id"]


def wait(client, url, state, condition=lambda d: True):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        row = client.get(url).json()
        if row.get("state") == state and condition(row):
            return row
        time.sleep(.02)
    pytest.fail(str(row)[:500])


def pending(client, url):
    req = wait(client, url, "needs_user")["request"]
    return url + "/requests/" + req["id"], req


@pytest.fixture
def live(hub, monkeypatch, tmp_path_factory):
    fixture = SimpleNamespace(mode="ok", error=False, user=10, node="n-1", calls=[])
    project = tmp_path_factory.mktemp("project")
    fixture.project = project
    if os.name != "nt":
        monkeypatch.setattr(access, "local_drive", lambda p: p.is_absolute())

    def tailscale(exe, command, *args, **kwargs):
        if command == "status":
            return {"Self": {"ID": "self", "UserID": 10}, "BackendState": "Running", "Peer": {
                "one": {"ID": "n-1", "UserID": 10, "HostName": "Phone"},
                "other": {"ID": "n-2", "UserID": 20}, "tag": {"ID": "tag", "Tags": ["a"], "UserID": 10},
                "shared": {"ID": "share", "ShareeNode": True, "UserID": 10}}}
        assert command == "whois" and args == ("--json", IP)
        if fixture.error:
            raise OSError
        return {"Node": {"StableID": fixture.node, "User": fixture.user}, "UserProfile": {"ID": fixture.user}}

    def locate():
        fixture.calls.append("probe")
        return Path(sys.executable)

    def manager(*args):
        fixture.manager = tasks.CodexTasks(*args)
        return fixture.manager

    monkeypatch.setattr(main, "CodexTasks", manager)
    # ASGI TestClient has no real TCP socket.
    monkeypatch.setattr(main.LoopbackPeers, "resolve", lambda *_: True)
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ("tailscale.exe",))
    monkeypatch.setattr(setup_api, "tailscale_json", tailscale)
    monkeypatch.setattr(tasks, "locate", locate)
    monkeypatch.setattr(rpc, "server_args", lambda exe: [str(exe), "-u", str(Path(__file__).with_name("fake_codex.py")),
                                                      fixture.mode])
    app, client = hub.create(codex_tasks={"enabled": True, "devices": [DEVICE],
                                         "projects": [{"id": "p", "name": "Example", "path": str(project)}]})
    with client:
        pair_client(app, client)
        fixture.app, fixture.host = app, client
        fixture.remote = TestClient(app, base_url=f"http://{IP}:3993", client=(IP, 50100))
        fixture.remote.portal = client.portal
        yield fixture


def test_initial_and_live_control_flag_without_rows_or_collection(live):
    client = live.host
    with metrics_socket(live.app, client) as socket:
        for enabled in (True, False, True):
            if enabled != live.manager.config.enabled:
                assert client.patch(CONFIG, json={"codex_tasks": {"enabled": enabled}}).status_code == 200
            frame = next_task_frame(socket)
            assert frame == {"type": "ai_tasks", **client.get("/api/ai-tasks").json()}
            assert frame["codex_tasks_enabled"] is enabled and not frame["enabled"] and not frame["tasks"]


def test_expiry_reveals_same_collected_thread_atomically(live):
    client, hub = live.host, live.manager.hub
    assert client.patch(CONFIG, json={"ai_tasks": {"enabled": True}}).status_code == 200
    row = wait(client, start(client, "done"), "completed")
    collected = task(row["id"], "completed", client="vitals")
    client.portal.call(hub.update_host_tasks, hub.collector, [collected])
    with metrics_socket(live.app, client) as socket:
        managed, = next_task_frame(socket)["tasks"]
        assert managed["managed"] and managed["id"] == row["status_id"]
        client.portal.call(live.manager.forget, row["id"])
        fallback, = next_task_frame(socket)["tasks"]
        assert fallback["id"] == managed["id"] and "managed" not in fallback and fallback["client"] == "vitals"


def test_devices_auth_revocation_and_setup(live):
    host, remote = live.host, live.remote
    devices = host.get(SETUP + "/devices").json()
    assert devices == {"devices": [{**DEVICE, "online": False, "os": ""}], "error": None}
    assert remote.get(SETUP + "/devices").status_code == 403
    assert remote.post(SETUP + "/check-project", json={}).status_code == 403
    for client in (host, remote):
        view = client.get(API + "/access").json()
        assert view["allowed"] and view["available"] and view["projects"] == [{"id": "p", "name": "Example"}]
        assert client.post(API, json=payload("done"), headers={"Origin": "http://other.test"}).status_code == 403
        assert client.post(API, json=payload("done"), headers={"sec-fetch-site": "cross-site"}).status_code == 403
    browser = TestClient(live.app, base_url="http://127.0.0.1:3993", client=("127.0.0.1", 50000))
    assert not browser.get(API + "/access").json()["allowed"]
    for headers in ({}, {"X-Forwarded-For": IP}, {"Tailscale-User-Login": "Phone"}):
        assert browser.post(API, json=payload("done"), headers=headers).status_code == 403
    live.manager.probes.cache.clear()
    live.error = True
    assert remote.get(API + "/access").json()["reason"] == "identity_unavailable"
    live.error, live.user = False, 20
    assert remote.get(API + "/unknown").status_code == 403
    live.manager.probes.cache.clear()
    live.user, live.node = 10, "not-listed"
    assert remote.get(API + "/access").json()["projects"] == []
    live.manager.probes.cache.clear()
    live.node = "n-1"
    url = start(remote, "command")
    req, _ = pending(remote, url)
    assert host.patch(CONFIG, json={"codex_tasks": {"devices": []}}).status_code == 200
    assert remote.post(req, json={"decision": "accept"}).status_code == 403
    assert remote.get(url).status_code == 403
    assert host.get(url).json()["pending_count"] == 1


def test_approval_race_privacy_and_idempotence(live, caplog):
    client = live.host
    body = payload("command")
    url = API + "/" + client.post(API, json=body).json()["id"]
    req, row = pending(client, url)
    assert row["decisions"] == ["accept", "acceptForSession", "decline"]
    assert "private-" not in req and not row["has_escapes"] and "net-canary" in row["extra_access"][0]
    assert client.post(API, json=body).json()["id"] == url.split("/")[-1]
    assert client.post(req, json={"decision": "acceptWithExecpolicyAmendment"}).status_code == 422
    with metrics_socket(live.app, client) as socket:
        frame = next_task_frame(socket)
        assert frame == {"type": "ai_tasks", **client.get("/api/ai-tasks").json()}
        status, = frame["tasks"]
        assert not frame["enabled"] and status["managed"] and status["client"] == "vitals"
        assert status["detail"] == "approval" and "canary" not in json.dumps(frame)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda c: c.post(req, json={"decision": "acceptForSession"}), [live.remote, client]))
        assert sorted(r.status_code for r in results) == [200, 409]
        assert "task" in next(r for r in results if r.status_code == 409).json()
        assert next_task_frame(socket)["tasks"][0]["revision"] > status["revision"]
    detail = wait(client, url, "completed")
    assert detail["result"] == "final-canary"
    assert [h["outcome"] for h in detail["history"]] == ["accepted_session"]
    audit = live.manager.audit.path.read_text()
    assert all(s not in audit for s in ("Example", "canary", "n-1", str(live.project)))
    assert "canary" not in caplog.text + client.get("/api/ai-tasks").text


@pytest.mark.parametrize("prompt", ["file", "huge", "long"])
def test_updated_approval_and_truncation(live, prompt):
    client = live.host
    url = start(client, prompt)
    req, row = pending(client, url)
    if prompt != "long":
        assert row["files"][0]["added"] == row["files"][0]["removed"] == 1
        wait(client, url, "needs_user", lambda d: d["request"]["id"] != row["id"])
        assert client.post(req, json={"decision": "accept"}).status_code == 409
        req, row = pending(client, url)
    if prompt == "file":
        assert "updated" in row["files"][0]["diff"] and row["decisions"] == ["accept", "decline"]
        assert client.post(req, json={"decision": "acceptForSession"}).status_code == 422
        decision = "accept"
    else:
        assert row["truncated"] and row["decisions"] == ["decline"]
        assert client.post(req, json={"decision": "accept"}).status_code == 422
        decision = "decline"
    assert client.post(req, json={"decision": decision}).status_code == 200
    wait(client, url, "completed")


@pytest.mark.parametrize("prompt", ["blocking", "async"])
def test_questions(live, prompt):
    client = live.host
    url = start(client, prompt)
    req, row = pending(client, url)
    assert row["kind"] == "question" and row["questions"][0]["title"] == "Colour"
    assert client.post(req, json={"answers": ["x" * 4001]}).status_code == 422
    if prompt == "blocking":
        assert client.post(req, json={"answers": ["Blue"]}).status_code == 422
    assert client.post(req, json={"answers": [row["questions"][0]["options"][0]["id"]]}).status_code == 200
    assert wait(client, url, "completed")["history"][0]["outcome"] == "answered"
    assert client.post(req, json={"answers": ["Red"]}).status_code == 409


@pytest.mark.parametrize("prompt", ["sleep", "early-end", "late-end", "late-ack", "async-final"])
def test_async_delivery_races(live, prompt):
    client = live.host
    url = start(client, prompt)
    row = wait(client, url, "needs_user", lambda d: d["result"] in ("still waiting", "finished anyway"))
    assert client.get("/api/ai-tasks").json()["tasks"][0]["detail"] == "question"
    req = url + "/requests/" + row["request"]["id"]
    server = live.manager.get(row["id"]).server
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: client.post(req, json={"answers": ["Blue"]}), range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    final = wait(client, url, "completed")
    assert [h["outcome"] for h in final["history"]] == ["answered"]
    if prompt == "sleep":
        assert final["result"] == "steered"
    elif prompt != "late-ack":
        assert final["result"] == "answered"
    assert server.process.wait(2) is not None


@pytest.mark.parametrize("prompt", ["queue", "two-ended"])
def test_several_questions_and_approval_order(live, prompt):
    client = live.host
    url = start(client, prompt)
    count = 3 if prompt == "queue" else 2
    wait(client, url, "needs_user", lambda d: d["pending_count"] == count)
    for title, answer in (("Colour", "Blue"), ("Size", "Large")):
        path, request = pending(client, url)
        assert request["questions"][0]["title"] == title
        client.post(path, json={"answers": [answer]}).raise_for_status()
    expected = ["answered", "answered"]
    if prompt == "queue":
        path, request = pending(client, url)
        assert request["kind"] == "command"
        client.post(path, json={"decision": "accept"}).raise_for_status()
        expected.append("accepted")
    assert [h["outcome"] for h in wait(client, url, "completed")["history"]] == expected


def test_interrupt_sleeping_question(live):
    url = start(live.host, "sleep")
    path, _ = pending(live.host, url)
    row = live.host.post(url + "/interrupt").json()
    assert row["state"] == "interrupted" and row["history"][0]["outcome"] == "expired"
    assert live.host.post(path, json={"answers": ["Blue"]}).status_code == 409


def test_outside_write_requires_a_single_decision_and_process_exits(live):
    client = live.host
    for decision, outcome in (("accept", "accepted"), ("decline", "declined")):
        body = {**payload("outside"), "access": "write"}
        tid = client.post(API, json=body).json()["id"]
        url = API + "/" + tid
        path, request = pending(client, url)
        assert request["kind"] == "command" and "C:/outside" in request["extra_access"][0]
        assert request["decisions"] == ["accept", "decline"]
        process = live.manager.get(tid).server.process
        assert process.poll() is None
        assert client.post(path, json={"decision": decision}).status_code == 200
        assert wait(client, url, "completed")["history"][0]["outcome"] == outcome
        assert client.post(path, json={"decision": decision}).status_code == 409
        assert process.wait(2) is not None


def test_status_and_whois_share_probe_budget(monkeypatch):
    clock = iter([0, 2.75])
    monkeypatch.setattr(access, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(access, "peers", lambda: ("tailscale", 1, {"device": {}}))

    def remaining(*args, timeout):
        assert timeout == .25
        return {"Node": {"User": 1, "StableID": "device"}, "UserProfile": {"ID": 1}}

    monkeypatch.setattr(setup_api, "tailscale_json", remaining)
    assert access.whois(IP) == "device"


def test_unknown_expired_and_interrupt(live, monkeypatch):
    monkeypatch.setattr(tasks, "CLEAN_TIMEOUT", .35)
    c = live.host
    assert wait(c, start(c, "unknown"), "completed")["steps"][0]["status"] == "declined"
    expired = start(c, "expired")
    assert wait(c, expired, "running", lambda d: d["history"])["history"][0]["outcome"] == "expired"
    pending_url = start(c, "command")
    key, _ = pending(c, pending_url)
    unclean = start(c, "unclean")
    assert c.post(API, json=payload("done")).status_code == 429
    for _ in range(2):
        assert c.post(pending_url + "/interrupt").json()["state"] == "interrupted"
    assert c.post(key, json={"decision": "accept"}).status_code == 409
    assert c.get(expired).json()["state"] == "running"
    assert c.post(unclean + "/interrupt").json()["state"] == "interrupted"
    assert c.get(expired).json()["state"] == "running"


@pytest.mark.parametrize("mode", ["unsafe", "mcp", "thread_mcp", "missing_roots"])
def test_fail_closed_before_turn(live, mode):
    live.mode = mode
    assert live.host.post(API, json=payload("done")).status_code == 409
    assert not live.manager.tasks
    assert ("mcp_tools" if "mcp" in mode else "unsafe_settings") in live.manager.audit.path.read_text()


@pytest.mark.parametrize("prompt", ["broken", "crash", "settings"])
def test_protocol_loss(live, prompt):
    c = live.host
    active = start(c, "command")
    wait(c, start(c, prompt), "error")
    assert wait(c, active, "needs_user")["pending_count"] == 1


def test_retention_and_feature_off(live, monkeypatch):
    c = live.host
    monkeypatch.setattr(tasks, "KEEP", .25)
    assert not live.calls and not any(t.active for t in live.manager.tasks.values())
    url = start(c, "done")
    assert len(wait(c, url, "completed")["result"]) == 20000
    time.sleep(.4)
    assert not any(t.active for t in live.manager.tasks.values()) and c.get(url).status_code == 404
    tid = start(c, "command").split("/")[-1]
    process = live.manager.tasks[tid].server.process
    assert c.patch(CONFIG, json={"codex_tasks": {"enabled": False}}).status_code == 200
    process.wait(3)
    live.calls.clear()
    assert c.get(API + "/access").json()["reason"] == "disabled"
    assert c.post(API, json=payload("done")).status_code == 409
    assert not live.calls and not live.manager.tasks


@pytest.mark.skipif(os.name != "nt", reason="Windows reparse points")
def test_project_save_resolves_junctions_and_start_checks_again(live, tmp_path_factory):
    import _winapi

    client = live.host
    base = tmp_path_factory.mktemp("links")
    junction = base / "work"
    _winapi.CreateJunction(str(live.project), str(junction))
    check = client.post(SETUP + "/check-project", json={"path": str(junction)})
    assert check.json() == {"name": live.project.name, "path": str(live.project.resolve())}
    item = {"name": "Project", "id": "p", "path": str(junction)}
    saved = client.patch(CONFIG, json={"codex_tasks": {"projects": [item]}})
    assert saved.json()["codex_tasks"]["projects"][0]["path"] == str(live.project.resolve())
    bad = base / "forbidden"
    _winapi.CreateJunction(str(live.manager.data_dir), str(bad))
    for path in (bad, live.manager.config_path.parent, base.parent, base.anchor, Path.home(), access.ROOT,
                 os.environ["SystemRoot"], os.environ["ProgramFiles"], "relative", r"\\server\share\project"):
        response = client.post(SETUP + "/check-project", json={"path": str(path)})
        assert response.status_code == 422 and response.headers["cache-control"] == "no-store"
    item["path"] = str(bad)
    assert client.patch(CONFIG, json={"codex_tasks": {"projects": [item]}}).status_code == 422
    live.project.rename(base / "old")
    _winapi.CreateJunction(str(live.manager.data_dir), str(live.project))
    assert client.post(API, json=payload("done")).status_code == 422
    assert not live.calls


def test_policy_verification(tmp_path):
    directory = tmp_path / "project"
    directory.mkdir()
    for access_mode in ("read", "write"):
        _, turn = tasks.overrides(directory, access_mode)
        policy = turn["sandboxPolicy"]
        result = dict(tasks.POLICY, cwd=str(directory), sandbox=policy, runtimeWorkspaceRoots=[str(directory)])
        tasks.verify(result, directory, access_mode)
        for changes in (dict(approvalPolicy="never"), dict(approvalsReviewer="other"), dict(cwd=str(tmp_path)),
                        dict(sandbox={**policy, "type": "dangerFullAccess"}),
                        dict(sandbox={**policy, "networkAccess": True}),
                        dict(sandbox={**policy, "writableRoots": [str(tmp_path)]})):
            with pytest.raises(rpc.Failure):
                tasks.verify({**result, **changes}, directory, access_mode)
        if access_mode == "write":
            for flag in ("excludeTmpdirEnvVar", "excludeSlashTmp"):
                with pytest.raises(rpc.Failure):
                    tasks.verify({**result, "sandbox": {**policy, flag: False}}, directory, access_mode)


def test_version_native_binary_environment_and_mcp_keys(tmp_path, monkeypatch):
    exe = tmp_path / "codex.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(rpc, "binaries", lambda env: [tmp_path / "codex.cmd", exe])
    monkeypatch.setattr(rpc, "probe", lambda *args: "codex-cli 0.178.9")
    with pytest.raises(rpc.Failure, match="codex_version"):
        rpc.locate()
    monkeypatch.setattr(rpc, "probe", lambda *args: "codex-cli 0.179.0")
    assert rpc.locate() == exe.resolve()
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setenv("_PYI_PARENT_PROCESS_LEVEL", "1")
    monkeypatch.setenv("PATH", str(tmp_path / "lib") + os.pathsep + str(tmp_path.parent))
    env = rpc.environment()
    assert "_PYI_PARENT_PROCESS_LEVEL" not in env and env["PATH"] == str(tmp_path.parent)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(rpc, "probe", lambda *args: "apps stable true\nmemories experimental false")
    name = 'x."\\\t文字😀='
    (tmp_path / "config.toml").write_text("[mcp_servers." + json.dumps(name, ensure_ascii=False) + "]", encoding="utf8")
    args = rpc.server_args(exe)
    assert args.count("--disable") == 2 and "notify=[]" in args
    assert "agents.enabled=false" in args
    assert tomllib.loads(args[-1]) == {"mcp_servers": {name: {"enabled": False}}}

    def older(path, *args):
        if "agents.enabled=false" in args:
            raise rpc.subprocess.CalledProcessError(1, args)
        return "multi_agent stable true"

    monkeypatch.setattr(rpc, "probe", older)
    args = rpc.server_args(exe)
    assert "agents.enabled=false" not in args and "multi_agent" in args


def test_audit_rotation_config_limits_and_missing_verified_ip(tmp_path):
    audit = tasks.Audit(tmp_path)
    for _ in range(300):
        audit.append(access.Actor("界" * 200, "node-private"), "start", "read", "started")
    files = list(tmp_path.glob("codex-audit*"))
    assert len(files) == 2 and max(f.stat().st_size for f in files) <= 256 * 1024
    assert all("node-private" not in f.read_text() for f in files)
    tasks.Audit(tmp_path / "absent").append(access.Actor("name"), "start", "write", "started")
    with pytest.raises(ValueError):
        CodexTasksConfig(devices=[{"node_id": str(i), "name": "phone"} for i in range(21)])
    with pytest.raises(ValueError):
        CodexTasksConfig(projects=[{"id": str(i), "name": "project", "path": "p"} for i in range(21)])
    app = FastAPI()
    app.include_router(tasks.codex_router(SimpleNamespace(config=CodexTasksConfig(enabled=True))))
    assert TestClient(app).post(API, json=payload("done")).status_code == 403


def test_unsupported_and_disabled_do_not_probe(live):
    live.manager.hub.windows_host = False
    view = live.host.get(API + "/access").json()
    assert view["reason"] == "unsupported" and not view["available"]
    assert live.host.post(API, json=payload("done")).status_code == 409
    assert live.host.patch(CONFIG, json={"codex_tasks": {"enabled": False}}).status_code == 200
    assert not live.calls


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_exit_with_inherited_stdout_and_fresh_server(live):
    url = start(live.host, "inherited")
    assert wait(live.host, url, "error")["error"] == "server_exit"
    assert not any(t.active for t in live.manager.tasks.values())
    # A later explicit start can use a fresh server without replaying the failed turn.
    second = start(live.host, "async")
    req, view = pending(live.host, second)
    assert view["kind"] == "question"
    assert live.host.post(req, json={"answers": ["Blue"]}).status_code == 200
    assert wait(live.host, second, "completed")["result"] == "answered"
    assert len(live.manager.tasks) == 2



def test_npm_bin_precedes_path_and_cmd_is_never_invoked(tmp_path, monkeypatch):
    npm = tmp_path / "npm"
    vendor = npm / "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor"
    binary = vendor / "x86_64-pc-windows-msvc/bin/codex.exe"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"MZ")
    (npm / "codex.cmd").write_text("shim")
    (tmp_path / "codex.exe").write_bytes(b"MZ")
    monkeypatch.setattr(rpc, "environment", lambda: {"PATH": os.pathsep.join(map(str, [tmp_path, npm]))})
    calls = []

    def version(path, *args):
        calls.append((path, args))
        return "codex-cli 0.179.0"

    monkeypatch.setattr(rpc, "probe", version)
    assert rpc.locate() == binary.resolve()
    assert calls == [(binary.resolve(), ("--version",))]



def serve_request(live, peer, local):
    scope = {"type": "http", "client": peer, "server": local, "method": "GET", "scheme": "http",
             "headers": [(b"host", b"pc.example.ts.net"), (b"x-forwarded-for", IP.encode()),
                         (b"x-forwarded-proto", b"https")]}
    req = tasks.Request(scope)
    middleware = main.PrivateNetwork(None, port=local[1])
    middleware.ingress_expires = float("inf")
    middleware.ingress = {"logged_in": True, "serve_enabled": True, "dns_name": "pc.example.ts.net"}
    portal = live.host.portal
    assert portal.call(middleware.accepts_ingress, peer[0], req.headers["host"], scope, req.headers)
    return portal.call(access.identify, req, live.manager)[0]


def test_forwarded_requires_live_peer_even_when_whois_cached(live, monkeypatch):
    peer, local = ("127.0.0.1", 51111), ("127.0.0.1", 3993)
    monkeypatch.setattr(access, "serve_peer", lambda p, l: (p, l) == (peer, local))
    assert serve_request(live, peer, local).node == DEVICE["node_id"]
    assert serve_request(live, ("127.0.0.1", 51112), local) is None
    monkeypatch.setattr(access, "serve_peer", lambda *_: False)
    assert serve_request(live, peer, local) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows TCP owner lookup")
def test_real_loopback_socket_cannot_forge_serve(live, monkeypatch):
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: (str(
        Path(os.environ["ProgramFiles"]) / "Tailscale/tailscale.exe"),))
    client, hub_end = socket.socketpair(socket.AF_INET)
    with client, hub_end:
        peer, local = hub_end.getpeername(), hub_end.getsockname()
        assert access.connection_pid(peer, local) == os.getpid()
        assert serve_request(live, peer, local) is None


def test_no_activity_revocation_pushes_opaque_settings_revision(live):
    with metrics_socket(live.app, live.host) as socket_:
        before = next_task_frame(socket_)
        live.host.patch(CONFIG, json={"codex_tasks": {"devices": []}}).raise_for_status()
        after = next_task_frame(socket_)
        assert before["codex_tasks_revision"] != after["codex_tasks_revision"]
        assert before["tasks"] == after["tasks"] == []
        assert "Phone" not in str(after) and str(live.project) not in str(after)


@pytest.mark.parametrize("race", ["replace", "revoke", "complete"])
def test_final_write_guard(live, race):
    client = live.host
    url = start(client, "file")
    wait(client, url, "needs_user", lambda d: "updated" in d["request"]["files"][0]["diff"])
    task_ = live.manager.get(url.split("/")[-1])

    async def blocked():
        actor = access.Actor("Phone", "n-1")
        original = task_.pending[0]
        async with task_.server.write_lock:
            answering = asyncio.create_task(task_.answer(original.view["id"], {"decision": "accept"}, actor))
            await asyncio.sleep(0)
            assert task_.claim.locked() and task_.pending[0] is original
            if race == "revoke":
                await live.manager.configure(live.manager.config.model_copy(update={"devices": []}))
            elif race == "replace":
                task_.item_event("item/fileChange/patchUpdated", {"itemId": original.item, "changes": []})
            else:
                task_.item_event("item/completed", {"item": {"id": original.item, "type": "fileChange"}})
                assert original.item not in task_.changes and not task_.pending
        if race == "revoke":
            with pytest.raises(tasks.HTTPException) as error:
                await answering
            assert error.value.status_code == 403
        else:
            assert (await answering).status_code == 409
        assert all(h["outcome"] == "expired" and h["device_name"] == "System" for h in task_.data["history"])
        assert task_.active

    client.portal.call(blocked)


@pytest.mark.parametrize("prompt", ["command", "async"])
def test_changed_directory_identity_and_live_project_removal(live, prompt):
    url = start(live.host, prompt)
    path, _ = pending(live.host, url)
    body = {"answers": ["Blue"]} if prompt == "async" else {"decision": "accept"}
    live.project.rename(live.project.with_name("old-" + live.project.name))
    live.project.mkdir()
    assert live.host.post(path, json=body).status_code == 422
    assert live.host.get(url).json()["request"]
    live.host.patch(CONFIG, json={"codex_tasks": {"projects": []}}).raise_for_status()
    assert live.host.get(url).json()["state"] == "interrupted"
    assert live.host.post(path, json=body).status_code == 409


def test_interrupt_before_binding_without_affecting_other_task(live):
    other = start(live.host, "command")
    pending(live.host, other)
    with ThreadPoolExecutor() as pool:
        starting = pool.submit(start, live.host, "slow")
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if len(live.manager.tasks) == 2:
                break
            time.sleep(.01)
        task_ = list(live.manager.tasks.values())[-1]
        url = API + "/" + task_.id
        assert live.host.get(url).json()["state"] == "starting"
        assert live.host.post(url + "/interrupt").json()["state"] == "interrupted"
        assert starting.result() == url and task_.server.closed
    assert live.host.get(other).json()["state"] == "needs_user"


def test_hung_task_shutdown_overlaps_connection_drain(live, monkeypatch):
    import uvicorn
    from backend.streaming import HubServer

    url = start(live.host, "hang")
    task_ = live.manager.get(url.split("/")[-1])

    async def drain(server, sockets=None):
        assert live.manager.shutdown
        with pytest.raises(tasks.HTTPException):
            live.manager.check(access.Actor("host"))
        await asyncio.sleep(.4)
        assert task_.server.closed
        await live.manager.stop()

    monkeypatch.setattr(tasks, "CLEAN_TIMEOUT", .2)
    monkeypatch.setattr(uvicorn.Server, "shutdown", drain)
    server = HubServer(uvicorn.Config(live.app, timeout_graceful_shutdown=5))
    live.host.portal.call(server.shutdown)
    task_.server.process.wait(2)
    assert not live.manager.tasks and not live.manager.ids


def test_idempotency_conflict_and_expired_retry(live):
    body = payload("done")
    tid = live.host.post(API, json=body).json()["id"]
    wait(live.host, API + "/" + tid, "completed")
    for change in ({"prompt": "other"}, {"project_id": "other"}, {"access": "write"}):
        assert live.host.post(API, json={**body, **change}).status_code == 409
    live.host.portal.call(live.manager.forget, tid)
    assert live.host.post(API, json=body).status_code == 409
    assert not live.manager.tasks


def test_uuid_capacity_preserves_unexpired_fingerprints(live):
    body = payload("done")
    tid = live.host.post(API, json=body).json()["id"]
    wait(live.host, API + "/" + tid, "completed")
    live.host.portal.call(live.manager.forget, tid)
    ids = live.manager.ids
    for _ in range(1023):
        ids[uuid4()] = b"old", "forgotten", time.monotonic() + 60
    assert live.host.post(API, json=payload("done")).status_code == 429
    assert live.host.post(API, json=body).status_code == 409
    assert live.host.post(API, json={**body, "access": "write"}).status_code == 409
    ids[next(reversed(ids))] = b"old", "forgotten", 0
    wait(live.host, start(live.host, "done"), "completed")
    assert len(ids) == 1024


def test_three_servers_allow_shared_executor_work(live):
    async def scenario():
        loop = asyncio.get_running_loop()
        await asyncio.to_thread(lambda: None)
        previous = loop._default_executor
        pool = ThreadPoolExecutor(2)
        loop.set_default_executor(pool)
        try:
            async with asyncio.timeout(6):
                for _ in range(3):
                    await live.manager.start(access.Actor("host"), tasks.Start(**payload("sleep")))
                assert await asyncio.to_thread(lambda: True)
        finally:
            loop.set_default_executor(previous)
            pool.shutdown(wait=False)

    live.host.portal.call(scenario)


def test_shutdown_cancels_queued_identity_probes(live, monkeypatch):
    release = Event()
    calls = []
    original = setup_api.tailscale_json

    def slow(exe, command, *args, **kwargs):
        calls.append(command)
        release.wait(kwargs["timeout"])
        return original(exe, command, *args, **kwargs)

    monkeypatch.setattr(setup_api, "tailscale_json", slow)

    async def scenario():
        probes = live.manager.probes
        batch = [asyncio.create_task(probes.cached(access.whois, f"100.80.1.{i}")) for i in range(20)]
        try:
            async with asyncio.timeout(2):
                while len(calls) < 3:
                    await asyncio.sleep(.01)
                await live.manager.stop()
                with pytest.raises(OSError):
                    await live.manager.probes.cached(access.whois, IP)
                assert all(isinstance(r, OSError) for r in await asyncio.gather(*batch, return_exceptions=True))
        finally:
            release.set()
        await asyncio.sleep(.05)
        assert calls == ["status"] * 3 and not probes.running

    live.host.portal.call(scenario)


def test_escaped_command_end_to_end(live):
    url = start(live.host, "lines")
    path, view = pending(live.host, url)
    assert view["command"] == "echo\n\tline\nend\\u000d\\u202e\\u200b"
    assert view["has_escapes"] and view["decisions"] == ["decline"] and not view["truncated"]
    assert live.host.post(path, json={"decision": "accept"}).status_code == 422
    assert live.host.post(path, json={"decision": "decline"}).status_code == 200
    assert wait(live.host, url, "completed")["history"][0]["label"] == view["command"]


@pytest.mark.parametrize("command", [
    "\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -Command 'echo ok'",
    'PowerShell -command "echo ok"', 'cmd.exe /C "echo ok"', 'cmd /c echo ok',
])
def test_wrapper_preview(command):
    params = dict(itemId="i", turnId="t", kind="command", environmentId="local", cwd=r"D:\repo", command=command)
    pending_request = tasks.Pending.create(tasks.COMMAND, 1, params)
    assert pending_request.label() == pending_request.view["inner_command"] == "echo ok"
    assert pending_request.view["command"] == command
    assert pending_request.answer({"decision": "accept"}) == ("accepted", {"decision": "accept"})
    for other in ("echo " + command, command + " && more", "fake" + command, 'pwsh -Command "ok" trailing'):
        assert tasks.inner_command(other) is None


def test_project_display_paths(tmp_path):
    root = tmp_path.resolve()
    inside = root / "src" / "new.py"
    assert tasks.path_info(root, str(inside)) == dict(text=str(Path("src/new.py")), full=str(inside), outside=False)
    outside = root.parent / (root.name + "-other")
    assert tasks.path_info(root, str(outside)) == dict(text=str(outside), outside=True)
    assert tasks.path_info(root, "../outside")["outside"]


def test_task_display_snapshots(tmp_path):
    root = tmp_path.resolve()
    managed = tasks.Task.__new__(tasks.Task)
    managed.identity = (root, 1, 2)
    managed.data = dict(history=[], steps=[])
    managed.pending, managed.changes = [], {}
    managed.edits = tasks.codex_changes.Edits()
    managed.change = lambda **kwargs: None
    command = "pwsh -Command '" + "a" * 400 + "'"
    managed.item_event("item/started", dict(item=dict(id="i", type="commandExecution", command=command)))
    assert managed.data["steps"][0]["text"] == "a" * 300
    changes = [dict(path=str(root / "new"), kind=dict(type="add"), diff="new")]
    request = tasks.Pending.create(tasks.FILE, 1, dict(turnId="t", itemId="f", grantRoot=str(root.parent)), changes)
    managed.add_pending(request)
    assert request.view["extra_folders"]["0"]["info"]["outside"]
    assert request.view["files"][0]["path_info"]["full"] == str(root / "new")
    managed.record(request, tasks.SYSTEM, "declined")
    assert managed.data["history"][0]["label"] == managed.data["steps"][-1]["text"] == "new"


def test_peer_display_names(monkeypatch):
    peers = {dns: dict(ID=dns, UserID=1, HostName=host, DNSName=dns + ".example.", Online=online)
             for dns, host, online in [("a", "", False), ("phone", "localhost", True),
                                       ("two", "Mac", True), ("one", "Mac", True)]}
    monkeypatch.setattr(setup_api, "tailscale_candidates", lambda: ["exe"])
    monkeypatch.setattr(setup_api, "tailscale_json", lambda *args, **kwargs: dict(
        Self=dict(ID="self", UserID=1), BackendState="Running", Peer=peers))
    assert [d["name"] for d in access.list_devices()["devices"]] == ["Mac (one)", "Mac (two)", "phone", "a"]


def test_command_context_and_raw_options():
    base = dict(itemId="i", turnId="t", kind="command", environmentId="local", cwd=r"D:\path", command=r"echo \u202e")
    for update in (dict(kind="humanCommand"), dict(kind="unknown"), dict(environmentId="remote"), dict(cwd=None)):
        with pytest.raises(ValueError):
            tasks.Pending.create(tasks.COMMAND, 1, {**base, **update})
    for update in (dict(kind="writeStdin"), dict(command=None), dict(cwd="path\u200b")):
        view = tasks.Pending.create(tasks.COMMAND, 1, {**base, **update}).view
        assert view["decisions"] == ["decline"] and not view["truncated"]
    view = tasks.Pending.create(tasks.COMMAND, 1, base).view
    assert not view["has_escapes"] and view["command"] == base["command"]
    change = dict(path="a → b", kind=dict(type="update", move_path="c\u200b"), diff="-a\r\n+\tb\n")
    view = tasks.Pending.create(tasks.FILE, 1, base, [change]).view
    assert view["files"][0]["path"] == "a → b" and view["files"][0]["move_path"] == r"c\u200b"
    assert view["files"][0]["diff"] == "-a\n+\tb\n" and view["decisions"] == ["decline"]
    raw = "a\u200b"
    q = tasks.Pending.create(tasks.QUESTION, None, dict(base, questions=[dict(title="?", options=[raw])]))
    option = q.view["questions"][0]["options"][0]
    assert option["label"] != raw and q.view["has_escapes"]
    assert q.answer({"answers": [option["id"]]}) == ("answered", raw)
    with pytest.raises(tasks.HTTPException):
        q.answer({"answers": ["\ud800"]})


def test_interrupt_wire_order_and_terminal_pagination(live, monkeypatch):
    url = start(live.host, "command")
    pending(live.host, url)
    active = live.manager.get(url.split("/")[-1])
    sent = []
    send = active.server.send

    async def capture(message, **kwargs):
        sent.append(message.get("method"))
        await send(message, **kwargs)

    monkeypatch.setattr(active.server, "send", capture)
    assert live.host.post(url + "/interrupt").json()["state"] == "interrupted"
    assert sent == ["turn/interrupt", "thread/backgroundTerminals/clean", "thread/backgroundTerminals/list"]
    assert active.server.closed
    if os.name == "nt":
        assert active.server.job.handle is None

    pages = []

    async def inventory(method, params):
        if method.endswith("/list"):
            pages.append(params.get("cursor"))
            return {"data": [], "nextCursor": None if params.get("cursor") else "more"}
        return {}

    monkeypatch.setattr(active.server, "call", inventory)
    live.host.portal.call(active.clean)
    assert pages == [None, "more"]


def test_coalesced_probe_results_and_negative_cache():
    async def scenario():
        probes = access.Probes()
        calls = []

        def lookup(value):
            calls.append(value)
            return value or None

        for key in ("node", ""):
            await asyncio.gather(*(probes.cached(lookup, key) for _ in range(20)))
            assert await probes.cached(lookup, key) == (key or None)
            _, expiry = probes.cache[lookup, key]
            assert 0 < expiry - time.monotonic() <= (30 if key else 5)
        assert calls == ["node", ""]

    asyncio.run(scenario())


def test_reject_oversized_input_and_failed_write_without_accept_history(live, monkeypatch):
    url = start(live.host, "command")
    path, _ = pending(live.host, url)
    task_ = live.manager.get(url.split("/")[-1])

    async def over_limit():
        with pytest.raises(rpc.Failure):
            await live.manager.event(task_.server, {"id": "oversized", "method": tasks.COMMAND, "params": {
                "threadId": task_.id, "turnId": task_.turn, "itemId": "different", "command": "x" * 524289}})
        assert len(task_.pending) == 1

    live.host.portal.call(over_limit)
    monkeypatch.setattr(task_.server.process.stdin, "write", lambda payload: 0)
    response = live.host.post(path, json={"decision": "accept"})
    assert response.json()["state"] == "error"
    assert [h["outcome"] for h in response.json()["history"]] == ["expired"]


def test_valid_directory_junction_retarget_before_first_turn(live, tmp_path_factory):
    if os.name != "nt":
        pytest.skip("Windows junctions")
    import _winapi
    live.project.rename(live.project.with_name("original-project"))
    _winapi.CreateJunction(str(tmp_path_factory.mktemp("also-valid")), str(live.project))
    assert live.host.post(API, json=payload("done")).status_code == 422
    assert not live.calls


@pytest.mark.parametrize("prompt,state", [("edits", "completed"), ("edit-error", "error"), ("edit-wait", "interrupted")])
def test_changes_survive_terminal_states(live, prompt, state):
    client = live.host
    url = start(client, prompt)
    if prompt == "edit-wait":
        wait(client, url, "running", lambda d: d["changes"]["commands"])
        client.post(url + "/interrupt")
    detail = wait(client, url, state)
    changes = client.get(url + "/changes")
    assert changes.headers["cache-control"] == "no-store"
    data = changes.json()
    assert detail["changes"] == dict(files=1, added=1, removed=1, commands=1, revision=data["revision"])
    assert data["commands"] == 1 and not data["truncated"] and data["scope"] == "task"
    assert data["files"][0]["rounds"] == [{"round": 1, "diff": "@@ -1 +1 @@\n-before\n+after\n"}]
    client.portal.call(live.manager.forget, detail["id"])
    assert client.get(url + "/changes").status_code == 404


def test_changes_followup_reverts_and_only_one_baseline(live, monkeypatch):
    calls = []

    def capture(*args, **kwargs):
        calls.append(kwargs)
        raise tasks.codex_git.Unavailable("timeout")

    monkeypatch.setattr(tasks.codex_git, "snapshot", capture)
    client = live.host
    url = start(client, "async")
    req, question = pending(client, url)
    client.post(req, json={"answers": [question["questions"][0]["options"][0]["id"]]})
    summary = wait(client, url, "completed")["changes"]
    assert summary["files"] == 1 and summary["added"] == summary["removed"] == 2
    edits = client.get(url + "/changes").json()
    assert [r["round"] for r in edits["files"][0]["rounds"]] == [1, 2]
    assert edits["files"][0]["rounds"][1]["diff"].endswith("-after\n+before\n")
    assert len(calls) == 1 and calls[0]["baseline"] and 0 < calls[0]["timeout"] <= 3


def test_project_squatted_preview_base(live):
    from backend.tests.test_codex_changes import git
    git(live.project, "init", "-q")
    base = live.manager.data_dir / "git-preview"
    base.write_bytes(b"occupied")
    url = start(live.host, "done")
    wait(live.host, url, "completed")
    response = live.host.get(url + "/changes/project")
    assert response.status_code == 200
    assert response.json() == tasks.codex_git.unavailable("failed")
    assert base.read_bytes() == b"occupied"


def test_project_routes_and_auth(live, monkeypatch, tmp_path_factory):
    from backend.tests.test_codex_changes import git
    home = tmp_path_factory.mktemp("git-home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    client, remote = live.host, live.remote
    git(live.project, "init", "-q")
    (live.project / "old").write_bytes(b"dirty\n")
    url = start(client, "done")
    detail = wait(client, url, "completed")
    assert detail["changes"] == dict(files=0, added=0, removed=0, commands=0, revision=0)
    (live.project / ".env").write_bytes(b"secret-canary")
    (live.project / "new").write_bytes(b"hello\n")
    project = url + "/changes/project"
    response = remote.get(project)
    assert response.headers["cache-control"] == "no-store" and response.json()["available"]
    files = {row["path"]: row for row in response.json()["files"]}
    assert files["old"]["before_task"] and not files["new"]["before_task"]
    assert remote.get(project + "/no-such-file").status_code == 404
    assert remote.get(project + "/" + files[".env"]["id"]).status_code == 409
    preview = project + "/" + files["new"]["id"]
    assert "+hello" in remote.get(preview).json()["diff"]
    assert client.patch(CONFIG, json={"codex_tasks": {"devices": []}}).status_code == 200
    for path in (url + "/changes", project, preview):
        response = remote.get(path)
        assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    live.project.rename(live.project.with_name("previous-project-dir"))
    live.project.mkdir()
    assert client.get(project).json()["reason"] == "unsafe_repo"
    assert client.patch(CONFIG, json={"codex_tasks": {"enabled": False}}).status_code == 200
    for path in (url + "/changes", project, preview):
        assert client.get(path).status_code == 409


def test_project_reauthorizes_and_throttles(live, monkeypatch):
    client, remote = live.host, live.remote
    urls = [start(client, "done") + "/changes/project" for _ in range(3)]
    gates = [Event(), Event()]
    release = Event()

    def block(*args, **kwargs):
        next(event for event in gates if not event.is_set()).set()
        release.wait(4)
        return {"private": True}

    monkeypatch.setattr(tasks.codex_git, "snapshot", block)
    with ThreadPoolExecutor() as pool:
        first = pool.submit(remote.get, urls[0])
        assert gates[0].wait(2)
        assert client.get(urls[0]).status_code == 429
        second = pool.submit(client.get, urls[1])
        assert gates[1].wait(2)
        assert client.get(urls[2]).status_code == 429
        assert client.patch(CONFIG, json={"codex_tasks": {"devices": []}}).status_code == 200
        release.set()
        assert first.result().status_code == 403 and second.result().status_code == 200


def test_baseline_parallel_timeout_and_slot_recovery(live, monkeypatch):
    running = Event()
    release = Event()
    times = []
    original = rpc.Server.call

    def blocked(*args, **kwargs):
        if kwargs["baseline"]:
            running.set()
            release.wait(5)
            return {"too late"}
        return {"available": True}

    async def observe(server, method, *args, **kwargs):
        if method == "thread/start":
            assert await asyncio.to_thread(running.wait, 1)
            times.append(time.monotonic())
        elif method == "turn/start":
            times.append(time.monotonic())
        return await original(server, method, *args, **kwargs)

    monkeypatch.setattr(tasks.codex_git, "snapshot", blocked)
    monkeypatch.setattr(rpc.Server, "call", observe)
    try:
        url = start(live.host, "done")
        assert times[1] - times[0] < 1.6
        assert not live.manager.git_runs
        assert live.host.get(url + "/changes/project").json()["available"]
    finally:
        release.set()
    assert live.manager.tasks[url.split("/")[-1]].before is None


def test_project_rechecks_identity_after_read(live, monkeypatch):
    url = start(live.host, "done")
    wait(live.host, url, "completed")

    def swap(*args, **kwargs):
        live.project.rename(live.project.with_name("replaced-" + live.project.name))
        live.project.mkdir()
        return {"private": True}

    monkeypatch.setattr(tasks.codex_git, "snapshot", swap)
    result = live.host.get(url + "/changes/project").json()
    assert result["reason"] == "unsafe_repo" and "private" not in result
