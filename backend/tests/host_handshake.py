"""Desktop-side reference implementation for in-process host API tests."""

import hmac
import secrets


def request_code(browser, secret):
    client = secrets.token_hex(16)
    response = browser.post("/api/host/challenge", json={"client_nonce": client})
    response.raise_for_status()
    challenge = response.json()
    server = challenge["server_nonce"]
    expected = hmac.digest(secret.encode(), f"hub|{client}|{server}".encode(), "sha256").hex()
    assert hmac.compare_digest(expected, challenge["hub_proof"])
    desktop = hmac.digest(secret.encode(), f"desktop|{server}|{client}".encode(), "sha256").hex()
    return browser.post("/api/host/code", json={"client_nonce": client, "server_nonce": server,
                                                "desktop_proof": desktop})
