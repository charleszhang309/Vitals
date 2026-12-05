from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
import re
import shutil
import subprocess
from threading import Lock
from types import SimpleNamespace
from uuid import UUID
from zipfile import ZipFile

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from backend import backup, scratchpad_receipts as receipts
from backend.tests.hostauth import host_client
from backend.agents import AgentRegistry
from backend.config import Settings
from backend.main import create_app
from backend.scratchpad import Scratchpad


ENROLLMENT_AUTH = {"Authorization": "Bearer paired-agent"}


@pytest.fixture
def store(tmp_path):
    scratch = Scratchpad(tmp_path / "fixture")
    scratch.initialize()
    return scratch


@pytest.fixture
def paired_remote(store):
    app = create_app(Settings(agents={"token": "paired-agent"}), data_dir=store.database.parent,
                     tailnet_listeners={"100.100.0.1"})
    remote = TestClient(app, base_url="http://100.100.0.1:3993", client=("100.100.0.7", 1234))
    bearers = {}
    for device in ("studio", "laptop"):
        enrolled = remote.post(f"/api/agents/{device}/enroll", headers=ENROLLMENT_AUTH,
                               json={"kind": "agent", "name": device})
        token = enrolled.raise_for_status().json()["device_token"]
        bearers[device] = {"Authorization": "Bearer " + token}
        response = remote.post(f"/api/agents/{device}/heartbeat", headers=bearers[device],
                               json={"os": "macos", "name": device, "timestamp": datetime.now(timezone.utc).isoformat()})
        response.raise_for_status()
    return remote, bearers


def test_receipt_code_requires_agent_bearer_and_known_device(paired_remote):
    remote, bearers = paired_remote
    issue = "/api/agents/studio/receipt-code"
    for headers in ({}, {"Authorization": "Bearer wrong"}, bearers["laptop"], ENROLLMENT_AUTH):
        assert remote.post(issue, headers=headers).status_code == 401
    for device in ("unknown", "hub"):
        assert remote.post(f"/api/agents/{device}/receipt-code", headers=bearers["studio"]).status_code == 401
    assert remote.post("/api/agents/hub/enroll", headers=ENROLLMENT_AUTH,
                       json={"kind": "agent", "name": "Hub"}).status_code == 422


def test_receipt_code_per_device_limit_and_expiry(paired_remote, monkeypatch):
    remote, bearers = paired_remote
    now = 1000
    monkeypatch.setattr("backend.agents.monotonic", lambda: now)
    issue = "/api/agents/studio/receipt-code"
    for _ in range(3):
        assert remote.post(issue, headers=bearers["studio"]).status_code == 200
    now += 59
    assert remote.post(issue, headers=bearers["studio"]).status_code == 429
    assert remote.post("/api/agents/laptop/receipt-code", headers=bearers["laptop"]).status_code == 200
    now += 1
    issued = remote.post(issue, headers=bearers["studio"])
    assert issued.status_code == 200
    now += 300
    expired = remote.post("/api/scratchpad/device-session", json={"target": "studio", "code": issued.json()["code"]})
    assert expired.status_code == 403


def test_device_sessions_through_serve_and_same_address_isolation(store, paired_remote, monkeypatch):
    remote, bearers = paired_remote
    peer = ("127.0.0.1", 1234)
    local = host_client(remote.app)
    local.headers["X-Vitals-Device-Id"] = "hub"
    dns = "vitals.example.ts.net"
    origin = f"https://{dns}"
    state = {"logged_in": True, "dns_name": dns, "serve_enabled": True}
    monkeypatch.setattr("backend.main.tailscale_candidates", lambda: ())
    monkeypatch.setattr("backend.main.tailscale_status", lambda *_: (None, state))

    async def serve(scope, receive, send):
        # The browser sees HTTPS. Serve forwards HTTP to the hub's loopback socket.
        await remote.app({**scope, "scheme": "http", "server": ("127.0.0.1", 3993)}, receive, send)

    headers = {"Origin": origin, "X-Forwarded-Proto": "https", "X-Forwarded-For": "100.100.0.7"}
    viewer = TestClient(serve, base_url=origin, client=peer, headers=headers)
    stranger = TestClient(serve, base_url=origin, client=peer, headers=headers)
    scratch = "/api/scratchpad"
    mac = {"X-Vitals-Device-Id": "studio"}
    item = store.add_text("hello")["id"]
    send = f"{scratch}/{item}/deliveries"
    inbox = local.post(send, json={"target": "studio"}).json()
    assert stranger.post(send, headers=mac, json={"target": "hub"}).status_code == 403
    anonymous = stranger.post(send, json={"target": "studio"})
    assert anonymous.status_code == 201 and anonymous.json() == {}
    assert "incoming" not in stranger.get(scratch, headers=mac).json()[0]
    issued = remote.post("/api/agents/studio/receipt-code", headers=bearers["studio"])
    assert issued.status_code == 200 and issued.headers["cache-control"] == "no-store"
    code = issued.json()["code"]
    assert re.fullmatch(r"[0-9a-f]{16}", code)
    redeem = scratch + "/device-session"
    assert remote.post(redeem, json={"target": "laptop", "code": code}).status_code == 403
    login = viewer.post(redeem, json={"target": "studio", "code": code})
    assert login.status_code == 204 and "HttpOnly" in login.headers["set-cookie"] and "Secure" in login.headers["set-cookie"]
    assert stranger.post(redeem, json={"target": "studio", "code": code}).status_code == 403
    listed = viewer.get(scratch, headers=mac)
    assert listed.headers["X-Vitals-Device-Id"] == "studio"
    assert listed.json()[0]["incoming"][0]["delivered_at"]
    assert {row["sender"] for row in listed.json()[0]["incoming"]} == {"hub", ""}
    assert viewer.post(send + "/open", headers=mac, json={"ids": [inbox["id"]]}).status_code == 204
    assert local.get(scratch).json()[0]["sent"][0]["opened_at"]
    outbox = viewer.post(send, headers=mac, json={"target": "hub"}).json()
    cancel = f"{scratch}/deliveries/{outbox['id']}"
    assert viewer.delete(cancel, headers={"X-Vitals-Device-Id": "laptop"}).status_code == 403
    assert stranger.delete(cancel, headers=mac).status_code == 403
    assert viewer.delete(cancel, headers=mac).status_code == 204
    restored = AgentRegistry(store.connect)
    restored.restore_profiles()
    assert restored.receipt_identity("studio", login.cookies["vitals_scratchpad_session"]) == "studio"


def test_idle_receipt_reads_and_indexed_transitions(store, monkeypatch):
    note = store.add_text("note")
    receipts.send(store, note["id"], "hub", "mac")
    assert receipts.attach(store, [note.copy()], "mac")
    statements = []
    connect = store.connect

    @contextmanager
    def traced():
        with connect() as db:
            db.set_trace_callback(statements.append)
            yield db

    monkeypatch.setattr(store, "connect", traced)
    with connect() as writer:
        writer.execute("BEGIN IMMEDIATE")
        for device, field in (("mac", "incoming"), ("hub", "sent")):
            item = note.copy()
            assert not receipts.attach(store, [item], device)
            assert item[field][0]["delivered_at"]
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    with connect() as db:
        for predicate, index in (("sender='hub'", "scratchpad_outbox"),
                                 ("expired=0 AND created_at<'2001'", "scratchpad_expiry")):
            plan = db.execute(f"EXPLAIN QUERY PLAN SELECT id FROM scratchpad_deliveries WHERE {predicate}").fetchall()
            assert any(index in row[3] for row in plan)
        db.execute("UPDATE scratchpad_deliveries SET created_at='2000-01-01'")
    assert receipts.attach(store, [note.copy()], "hub")
    assert not receipts.attach(store, [note.copy()], "hub")


@pytest.fixture
def backups(store):
    with store.connect() as db:
        db.execute("CREATE TABLE todos(id INTEGER PRIMARY KEY, title TEXT, day TEXT, done INTEGER)")
        db.execute("CREATE TABLE habits(id INTEGER PRIMARY KEY, title TEXT)")
    return backup.Backups(store, store.database.parent, Lock())


def archive(backups):
    stream = BytesIO()
    with ZipFile(stream, "w") as output:
        output.writestr("app.db", backups.store.database.read_bytes())
    return stream


def test_preview_replaces_previous_and_expires_on_access(backups, monkeypatch):
    clock = [1000]
    monkeypatch.setattr(backup, "monotonic", lambda: clock[0])
    stream = archive(backups)
    old, current = [UUID(backups.stage(stream, inspect=True)["stage_id"]) for _ in range(2)]
    paths = list(backups.work.glob("preview-*"))
    assert paths == [backups.work / f"preview-{current.hex}"]
    with pytest.raises(HTTPException) as replaced:
        backups.finish_preview(old, restore=True)
    assert replaced.value.status_code == 404
    clock[0] += 901
    with pytest.raises(HTTPException) as expired:
        backups.finish_preview(current, restore=True)
    assert expired.value.status_code == 410 and not paths[0].exists()


@pytest.mark.parametrize("space_limited", [True, False])
def test_stage_checks_bytes_before_extraction(backups, monkeypatch, space_limited):
    stream = archive(backups)
    if space_limited:
        monkeypatch.setattr(backup.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    else:
        monkeypatch.setattr(backup, "ARCHIVE_LIMIT", 1)
    monkeypatch.setattr(backup, "extract_backup", lambda *_: pytest.fail("extraction started"))
    with pytest.raises(HTTPException) as rejected:
        backups.stage(stream, inspect=True)
    assert rejected.value.status_code == (507 if space_limited else 413)
    assert not list(backups.work.glob("preview-*"))


def test_locked_cancel_and_startup_retry_cleanup(backups, monkeypatch):
    stream = archive(backups)
    token = UUID(backups.stage(stream, inspect=True)["stage_id"])
    path = backups.work / f"preview-{token.hex}"
    remove = backup.shutil.rmtree
    locked = True

    def windows_remove(directory, *args, **kwargs):
        if locked and Path(directory) == path:
            raise PermissionError("sharing violation")
        return remove(directory, *args, **kwargs)

    monkeypatch.setattr(backup.shutil, "rmtree", windows_remove)
    app = FastAPI()
    app.include_router(backup.backup_router(backups))
    api = TestClient(app)
    assert api.delete(f"/api/system/backup/inspect/{token}").status_code == 204
    assert api.post(f"/api/system/backup/restore/{token}").status_code == 404
    restarted = backup.Backups(backups.store, backups.data_dir, Lock())
    with restarted.session():
        assert path.is_dir()
        with pytest.raises(HTTPException) as busy:
            restarted.stage(stream, inspect=True)
        assert busy.value.status_code == 409
        locked = False
        restarted.stage(stream, inspect=True)
        assert not path.exists()


@pytest.mark.parametrize("legacy", [True, False])
def test_restore_with_or_without_receipts(backups, legacy):
    note = backups.store.add_text("portable note")
    receipts.send(backups.store, note["id"], "hub", "mac")
    if legacy:
        with backups.store.connect() as db:
            db.execute("DROP TABLE scratchpad_deliveries")
    backups.stage(archive(backups))
    with backups.restore_on_startup():
        assert backups.store.list_items()[0]["text"] == "portable note"
        assert receipts.send(backups.store, note["id"], "hub", "mac")["item_id"] == note["id"]


def test_scratchpad_card_rendering():
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    if not shutil.which("node") or not (frontend / "node_modules/jsdom").is_dir():
        pytest.skip("requires the frontend test dependencies")
    subprocess.run(["node", "--input-type=commonjs", "-"], cwd=frontend, input=CARD_TEST,
                   text=True, encoding="utf-8", check=True, timeout=45)


CARD_TEST = r"""
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
require.extensions['.css'] = () => {};
const { window } = new JSDOM('', { url: 'https://hub.test' });
Object.assign(globalThis, { window, document: window.document, HTMLElement: window.HTMLElement,
  Element: window.Element, SVGElement: window.SVGElement, React: require('react') });
window.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {} });
const load = require('jiti').createJiti(process.cwd() + '/package.json', {
  jsx: true, fsCache: false, extensions: ['.js', '.jsx', '.mjs', '.cjs'],
});
const Page = load('./src/ScratchpadPage.jsx').default;
const { I18nProvider } = load('./src/i18n/index.jsx');
const { render, screen, fireEvent, waitFor, cleanup } = require('@testing-library/react');
let opened = false;
let timestampReads = 0;
global.fetch = async (url) => {
  if (url.pathname.endsWith('/open')) { opened = true; return new Response(null, { status: 204 }); }
  const item = { id: 1, kind: 'text', text: 'Short note',
    get created_at() { timestampReads++; return '2026-12-04T12:00:00Z'; },
    incoming: opened ? [] : [{ id: 2, sender: 'mac' }] };
  return { ok: true, headers: new Headers({ 'X-Vitals-Device-Id': 'hub' }), json: async () => [item] };
};
(async () => {
  render(React.createElement(I18nProvider, null, React.createElement(Page, { directHost: true })));
  const expand = await screen.findByRole('button', { name: 'Expand' });
  const before = timestampReads;
  assert.ok(before > 0);
  fireEvent.change(document.querySelector('.composer textarea'), { target: { value: 'draft' } });
  assert.equal(timestampReads, before, 'typing re-rendered an unchanged card');
  fireEvent.click(expand);
  await waitFor(() => { assert.ok(opened); assert.ok(!document.querySelector('[data-incoming]')); });
  fireEvent.click(screen.getByRole('button', { name: 'Collapse' }));
  assert.ok(!document.querySelector('textarea.text-expand'));
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => {
  cleanup();
  window.close();
  process.exit(process.exitCode || 0);
});
"""


def test_preview_deadline_cleans_abandoned_directory_without_maintenance(backups, monkeypatch):
    from unittest.mock import Mock
    timer = Mock()
    schedule = Mock(return_value=timer)
    monkeypatch.setattr(backup, "Timer", schedule)
    preview = backups.stage(archive(backups), inspect=True)
    assert preview["legacy_format"]
    seconds, expire, args, kwargs = schedule.call_args.args
    assert seconds == 900
    timer.start.assert_called_once()
    expire(*args, **kwargs)
    assert backups.preview is None and not list(backups.work.glob("preview-*"))
    timer.cancel.assert_called_once()
