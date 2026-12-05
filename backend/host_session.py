"""Process-local credentials for the hub's direct-loopback administration surface."""

import hashlib
import hmac
import logging
import os
import re
import secrets
import sys
from pathlib import Path
from threading import Lock
from time import monotonic, time

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import JSONResponse, Response

from .setup_api import PRIVATE, direct_setup_request, http_origin, json_object, loopback_ip


COOKIE = "vitals_host"
PROOF_HEADER = "X-Vitals-Host-Proof"
HOST_ONLY = {"detail": "只能在主机上更改", "code": "host_only"}
CODE_TTL = 600
MAX_SESSIONS = 16
CHALLENGE_TTL = 30
MAX_CHALLENGES = 64
CLIENT_NONCE = re.compile(r"[0-9a-f]{32}")
PROOF = re.compile(r"[0-9a-f]{64}")


def denied():
    return JSONResponse(HOST_ONLY, status_code=403, headers=PRIVATE)


def digest(value):
    return hashlib.sha256(value.encode()).digest()


class HostSessions:
    def __init__(self, secret=None):
        self._secret = (secret or secrets.token_urlsafe(32)).encode()
        self._challenges = {}
        self._codes = {}
        self._sessions = {}
        self._lock = Lock()

    def authenticates(self, secret):
        return secrets.compare_digest(self._secret, secret.encode())

    def _proof(self, role, first, second):
        return hmac.digest(self._secret, f"{role}|{first}|{second}".encode("ascii"), "sha256").hex()

    def challenge(self, client_nonce, channel):
        if not isinstance(client_nonce, str) or not CLIENT_NONCE.fullmatch(client_nonce):
            return None
        with self._lock:
            now = monotonic()
            self._challenges = {key: value for key, value in self._challenges.items() if value[0] > now}
            if client_nonce in self._challenges:
                return None
            if len(self._challenges) >= MAX_CHALLENGES:
                # Dict order is issue order. If every entry was consumed, reclaim
                # the oldest nonce reservation instead; its proof cannot be reused.
                oldest = next((key for key, (_, issued) in self._challenges.items() if issued is not None),
                              next(iter(self._challenges)))
                del self._challenges[oldest]
            server_nonce = f"{secrets.token_hex(32)}@{channel}"
            self._challenges[client_nonce] = (now + CHALLENGE_TTL, server_nonce)
        return {"server_nonce": server_nonce, "hub_proof": self._proof("hub", client_nonce, server_nonce)}

    def verifies_challenge(self, nonce, reply):
        server, proof = reply.get("server_nonce"), reply.get("hub_proof")
        return (isinstance(server, str) and server.isascii() and isinstance(proof, str)
                and PROOF.fullmatch(proof) is not None
                and hmac.compare_digest(self._proof("hub", nonce, server), proof))

    def finish(self, client_nonce, server_nonce, proof, channel):
        if not isinstance(client_nonce, str) or not isinstance(server_nonce, str) or not server_nonce.isascii():
            return False
        with self._lock:
            expiry, issued = self._challenges.get(client_nonce, (0, None))
            if not issued or expiry <= monotonic() or not issued.endswith("@" + channel):
                return False
            # Consume the attempt before checking its proof. Keep the client nonce
            # reserved until expiry or eviction. Reissuance gets a fresh server nonce.
            self._challenges[client_nonce] = (expiry, None)
            return (secrets.compare_digest(issued, server_nonce)
                    and isinstance(proof, str) and PROOF.fullmatch(proof) is not None
                    and secrets.compare_digest(self._proof("desktop", issued, client_nonce), proof))

    def issue(self):
        code = secrets.token_hex(32)
        with self._lock:
            now = monotonic()
            self._codes = {key: expiry for key, expiry in self._codes.items() if expiry > now}
            self._codes[digest(code)] = now + CODE_TTL
        return code

    def redeem(self, code, current_cookie):
        if not isinstance(code, str) or len(code) != 64 or not code.isascii():
            return None
        with self._lock:
            if self._codes.pop(digest(code), 0) <= monotonic():
                return None
            if current_cookie and digest(current_cookie) in self._sessions:
                return current_cookie
            session = secrets.token_urlsafe(32)
            if len(self._sessions) >= MAX_SESSIONS:
                del self._sessions[next(iter(self._sessions))]
            self._sessions[digest(session)] = None
            return session

    def valid(self, cookie):
        if not cookie:
            return False
        with self._lock:
            return digest(cookie) in self._sessions

    def origin_proof(self, cookie, port):
        return self._proof("browser", str(port), cookie)

    def backup_ticket(self, cookie):
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            key = digest(cookie)
            if key not in self._sessions:
                raise HostOnly()
            self._sessions[key] = (digest(ticket), monotonic() + 30)
        return ticket

    def consume_backup_ticket(self, cookie, ticket):
        with self._lock:
            key = digest(cookie)
            grant = self._sessions.get(key)
            if grant and grant[1] > monotonic() and secrets.compare_digest(grant[0], digest(ticket)):
                self._sessions[key] = None
                return True
            return False


def direct(request):
    return direct_setup_request(request.scope, request.headers, http_origin)


def socket_channel(request):
    # Use the TCP endpoints observed by the server, never the HTTP Host header.
    peer, local = request.scope.get("client"), request.scope.get("server")
    if not peer or not local or not peer[1] or not local[1]:
        return None
    return f"{peer[0]},{peer[1]}/{local[0]},{local[1]}"


def mac_private_volume(directory):
    import psutil

    # Match the volume by device number, including APFS firmlinks into the Data volume.
    number = directory.stat().st_dev
    for mount in psutil.disk_partitions(all=True):
        if mount.fstype.lower() not in {"apfs", "hfs"}:
            continue
        try:
            if os.stat(mount.mountpoint).st_dev == number:
                return "ignore-ownership" not in mount.opts.split(",")
        except OSError:
            continue
    return False


def publish_secret(data_dir: Path, secret: str):
    data_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin" and not mac_private_volume(data_dir):
        raise PermissionError("volume cannot enforce private ownership")
    staging = data_dir / (".host-" + secrets.token_hex(16) + ".tmp")
    if os.name == "nt":
        from .host_secret_windows import create_private_file
        fd = create_private_file(staging)
    else:
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as output:
            if sys.platform == "darwin":
                metadata = os.fstat(fd)
                if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
                    raise PermissionError("secret file is not owner-private")
            output.write(secret.encode("utf-8"))
        os.replace(staging, data_dir / "host.secret")
    finally:
        staging.unlink(missing_ok=True)


def pairing_directory(port):
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            return None
        root = Path(base)
    elif sys.platform == "darwin":
        root = Path.home() / "Library/Application Support"
    else:
        return None
    return root / "org.vitals.desktop" / "host-pairing" / str(port)


def startup_sessions(host, port, data_dir=None, discovery_dir=None):
    managed_secret = os.environ.pop("VITALS_HOST_SECRET", None)
    secret = managed_secret or secrets.token_urlsafe(32)
    for directory in dict.fromkeys((data_dir, discovery_dir)):
        if directory is not None:
            try:
                publish_secret(directory, secret)
            except OSError as error:
                logging.getLogger("uvicorn.error").warning(
                    "Could not publish private host.secret in %s: %s. Host pairing continues in memory.",
                    directory, error)
    sessions = HostSessions(secret)
    if not managed_secret:
        loopback = "[::1]" if ":" in host else (host if loopback_ip(host) else "127.0.0.1")
        logging.getLogger("uvicorn.error").info("Vitals host session: http://%s:%s/#host=%s",
                                                loopback, port, sessions.issue())
    return sessions


def socket_port(request):
    return request.scope["server"][1] or (443 if request.scope["scheme"] == "https" else 80)


def cookie_name(request):
    return f"{COOKIE}_{socket_port(request)}"


def is_host(request):
    if not direct(request) or not (cookie := request.cookies.get(cookie_name(request))):
        return False
    sessions = getattr(request.app.state, "host_sessions", None)
    supplied = request.headers.get(PROOF_HEADER, "")
    return (sessions is not None and PROOF.fullmatch(supplied) is not None and sessions.valid(cookie)
            and secrets.compare_digest(sessions.origin_proof(cookie, socket_port(request)), supplied))


def permits_backup_download(request):
    if request.method != "GET" or not direct(request):
        return False
    ticket = request.query_params.get("ticket")
    cookie = request.cookies.get(cookie_name(request))
    return bool(ticket and cookie and request.app.state.host_sessions.consume_backup_ticket(cookie, ticket))


class HostOnly(HTTPException):
    def __init__(self):
        super().__init__(403, HOST_ONLY["detail"], headers=PRIVATE)


async def require_host(request: Request):
    if not is_host(request):
        raise HostOnly()


def host_only_route(path, method):
    # The service supervisor must be able to identify its child before a webview exists.
    if path == "/api/setup/status":
        return False
    if path.startswith(("/api/setup/", "/api/system/backup/")) or path in {
        "/api/setup", "/api/system/backup", "/api/control/webhook/test",
        "/api/control/power/plans", "/api/control/power/slots", "/api/control/power/modes",
        "/api/ai/instructions", "/api/alerts/settings", "/api/alerts/task", "/api/rates/settings",
        "/api/scratchpad/settings", "/api/system/sampling",
    }:
        return True
    if path == "/api/ai/settings":
        return method == "PATCH"
    if path.startswith("/api/deck/plugins/"):
        return method in {"POST", "PUT", "DELETE"}
    # Removing a paired device revokes its identity.
    return method == "DELETE" and path.startswith("/api/agents/") and (
        path.count("/") == 3 or (path.count("/") == 4 and path.endswith("/token"))
    )


def host_router():
    router = APIRouter(prefix="/api/host", tags=["system"])

    @router.post("/restart-ticket")
    async def restart_ticket(request: Request):
        await require_host(request)
        expires = int(time()) + 20
        port = socket_port(request)
        signature = request.app.state.host_sessions._proof("restart", str(port), str(expires))
        return JSONResponse({"expires": expires, "signature": signature}, headers=PRIVATE)

    @router.post("/backup-ticket")
    async def backup_ticket(request: Request):
        await require_host(request)
        cookie = request.cookies[cookie_name(request)]
        return JSONResponse({"ticket": request.app.state.host_sessions.backup_ticket(cookie)}, headers=PRIVATE)

    @router.post("/challenge")
    async def challenge(request: Request):
        if not direct(request) or not (channel := socket_channel(request)):
            return denied()
        payload = await json_object(request, max_bytes=256)
        challenge = request.app.state.host_sessions.challenge(payload.get("client_nonce"), channel)
        return JSONResponse(challenge, headers=PRIVATE) if challenge else denied()

    @router.post("/code")
    async def issue(request: Request):
        if not direct(request) or not (channel := socket_channel(request)):
            return denied()
        payload = await json_object(request, allow_empty=True, max_bytes=512)
        sessions = request.app.state.host_sessions
        if not sessions.finish(payload.get("client_nonce"), payload.get("server_nonce"),
                               payload.get("desktop_proof"), channel):
            return denied()
        return JSONResponse({"code": sessions.issue()}, headers=PRIVATE)

    @router.post("/session")
    async def redeem(request: Request):
        if not direct(request):
            return denied()
        payload = await json_object(request, max_bytes=256)
        name = cookie_name(request)
        current = request.cookies.get(name)
        sessions = request.app.state.host_sessions
        session = sessions.redeem(payload.get("code"), current)
        if session is None:
            return denied()
        response = Response(status_code=204, headers=PRIVATE)
        # Keep standalone browsers paired across browser exits. Only this hub process
        # knows the hash, so even a persistent browser cookie dies at hub restart.
        response.set_cookie(name, session, max_age=400 * 86400, httponly=True,
                            samesite="strict", path="/", secure=request.url.scheme == "https")
        if current != session:
            response.headers["X-Vitals-New-Session"] = "1"
        response.headers[PROOF_HEADER] = sessions.origin_proof(session, socket_port(request))
        return response

    return router
