"""Desktop host authentication for isolated in-process hub tests."""

from fastapi.testclient import TestClient

from backend.host_session import HostSessions


HOST_DENIAL = {"detail": "只能在主机上更改", "code": "host_only"}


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
    assert client.cookies["vitals_host"]
    return client
