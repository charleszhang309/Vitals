"""Desktop host authentication for isolated in-process hub tests."""

from fastapi.testclient import TestClient

from backend.host_session import HostSessions, PROOF_HEADER


HOST_DENIAL = {"detail": "只能在主机上更改", "code": "host_only"}


def legacy_agent_app(settings, data_dir, **kwargs):
    """An in-process hub with the two pre-upgrade fixture identities."""
    from unittest.mock import patch
    from backend.agents import AgentRegistry
    from backend.main import create_app
    from backend.scratchpad import Scratchpad

    registry = AgentRegistry(Scratchpad(data_dir).connect)
    registry.legacy_ids.update({"macbook", "other"})
    with patch("backend.main.AgentRegistry", return_value=registry):
        return create_app(settings, data_dir, tailnet_listeners={"100.64.0.1"}, **kwargs)


def host_client(app, *, base_url="http://127.0.0.1:3993", peer="127.0.0.1"):
    """Provision the test hub's startup secret and redeem a code as the desktop."""
    secret = "test-desktop-host-secret"
    sessions = getattr(app.state, "host_sessions", None)
    if sessions is None or not sessions.authenticates(secret):
        app.state.host_sessions = HostSessions(secret)
    client = TestClient(app, base_url=base_url, client=(peer, 50000))
    from backend.tests.host_handshake import request_code; issued = request_code(client, secret)
    assert issued.status_code == 200, issued.text
    redeemed = client.post("/api/host/session", json={"code": issued.json()["code"]})
    assert redeemed.status_code == 204, redeemed.text
    client.headers[PROOF_HEADER] = redeemed.headers[PROOF_HEADER]
    port = client.base_url.port or (443 if client.base_url.scheme == "https" else 80)
    assert client.cookies[f"vitals_host_{port}"]
    return client


def pair_client(app, client):
    paired = host_client(app, base_url=str(client.base_url))
    client.cookies.update(paired.cookies)
    client.headers[PROOF_HEADER] = paired.headers[PROOF_HEADER]
    return client
