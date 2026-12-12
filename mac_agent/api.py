"""Local configuration and the HTTPS connection shared by the two CLIs."""

from dataclasses import dataclass, field, replace
from hashlib import sha256
from ipaddress import ip_address, ip_network
import json
import os
import tempfile
from uuid import uuid4
from pathlib import Path
import re
import socket
import ssl
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic
from urllib.parse import urlsplit

import httpx
import httpcore
import truststore
from .state import load_state, save_state
from .localization import t

CONFIG_PATH = Path(__file__).with_name("config.json")
DEVICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PLACEHOLDER_TOKEN = "replace-with-windows-agents-token"
TAILNET = (ip_network("100.64.0.0/10"), ip_network("fd7a:115c:a1e0::/48"))
ENROLL_LIMIT = 4096


_resolvers = BoundedSemaphore(4)


def resolve(host, port, deadline):
    def lookup():
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if deadline is None:
        return lookup()
    if not _resolvers.acquire(blocking=False):
        raise httpcore.ConnectTimeout("Resolver busy")
    done = Event()
    result = []
    def worker():
        try:
            result.append(lookup())
        except Exception as exc:
            result.append(exc)
        finally:
            _resolvers.release()
            done.set()
    try:
        Thread(target=worker, daemon=True).start()
    except RuntimeError as exc:
        _resolvers.release()
        raise httpcore.ConnectError(str(exc)) from exc
    if not done.wait(max(0, deadline - monotonic())):
        raise httpcore.ConnectTimeout("Connection deadline exceeded")
    if isinstance(result[0], Exception):
        raise httpcore.ConnectError(str(result[0])) from result[0]
    return result[0]


def installation_id(path):
    identity = path.with_name(path.name + ".device-id")
    try:
        return identity.read_text(encoding="ascii")
    except FileNotFoundError:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
            staged.write(("mac-" + uuid4().hex).encode("ascii"))
        try:
            try:
                os.link(staged.name, identity)
            except FileExistsError:
                pass
        finally:
            os.unlink(staged.name)
        return identity.read_text(encoding="ascii")


class DeadlineStream(httpcore.NetworkStream):
    """Bound every socket operation, including partial HTTP headers or chunk framing."""
    def __init__(self, stream, deadline):
        self.stream = stream
        self.deadline = deadline

    def remaining(self, timeout):
        left = self.deadline - monotonic()
        if left <= 0:
            raise httpcore.ReadTimeout("Enrollment deadline exceeded")
        return min(left, timeout) if timeout is not None else left

    def read(self, max_bytes, timeout=None):
        return self.stream.read(max_bytes, self.remaining(timeout))

    def write(self, buffer, timeout=None):
        self.stream.write(buffer, self.remaining(timeout))

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        secured = self.stream.start_tls(ssl_context, server_hostname, self.remaining(timeout))
        return DeadlineStream(secured, self.deadline)

    def close(self):
        self.stream.close()

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)


class CandidateStream(httpcore.NetworkStream):
    """Delay address selection until httpcore completes TLS with the original hostname."""
    def __init__(self, candidates, first, deadline):
        self.candidates = candidates
        self.stream, self.attempt_deadline = first
        self.deadline = deadline

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        while True:
            budget = timeout
            if self.attempt_deadline is not None:
                left = max(0, self.attempt_deadline - monotonic())
                budget = left if timeout is None else min(left, timeout)
            try:
                if budget is not None and budget <= 0:
                    raise httpcore.ConnectTimeout("Connection deadline exceeded")
                secured = self.stream.start_tls(ssl_context=ssl_context, server_hostname=server_hostname, timeout=budget)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                self.stream.close()
                candidate = next(self.candidates, None)
                if candidate is None:
                    raise
                self.stream, self.attempt_deadline = candidate
            else:
                return DeadlineStream(secured, self.deadline) if self.deadline is not None else secured

    def close(self):
        self.stream.close()


class TailnetBackend(httpcore.SyncBackend):
    def __init__(self, origin, deadline=None, allow_loopback=False):
        self.origin = origin
        self.deadline = deadline
        self.local = allow_loopback and origin.scheme == "http" and is_loopback(origin.host)

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if (host != self.origin.host or port != (self.origin.port or (80 if self.local else 443))
                or not self.local and self.origin.scheme != "https"):
            raise httpcore.ConnectError("Device connections require the configured Tailscale HTTPS origin")
        deadline = self.deadline
        if timeout is not None:
            connect_by = monotonic() + timeout
            deadline = connect_by if deadline is None else min(deadline, connect_by)
        try:
            rows = resolve(host, port, deadline)
        except OSError as error:
            raise httpcore.ConnectError(str(error)) from error
        candidates = list(dict.fromkeys(ip_address(row[4][0]) for row in rows))
        allowed = [ip for ip in candidates if (ip.is_loopback if self.local else any(ip in net for net in TAILNET))]
        if not allowed:
            raise httpcore.ConnectError("No Tailscale address for the configured hub")
        connect = super().connect_tcp

        def candidates():
            for index, ip in enumerate(allowed):
                now = monotonic()
                attempt = timeout
                if deadline is not None:
                    remaining = deadline - now
                    if remaining <= 0:
                        raise httpcore.ConnectTimeout("Connection deadline exceeded")
                    attempt = remaining / (len(allowed) - index)
                    if timeout is not None:
                        attempt = min(timeout, attempt)
                try:
                    stream = connect(str(ip), port, attempt, local_address, socket_options)
                except (httpcore.ConnectError, httpcore.ConnectTimeout):
                    if index + 1 == len(allowed):
                        raise
                    continue
                yield stream, now + attempt if attempt is not None else None

        attempts = candidates()
        first = next(attempts)
        if not self.local:
            # TLS shares the connect budget. Only enrollment bounds later reads.
            return CandidateStream(attempts, first, self.deadline)
        return DeadlineStream(first[0], self.deadline) if self.deadline is not None else first[0]


class HubTransport(httpx.HTTPTransport):
    def __init__(self, origin, deadline, allow_loopback):
        self.origin = origin
        self._pool = httpcore.ConnectionPool(ssl_context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
                                             network_backend=TailnetBackend(origin, deadline, allow_loopback))

    def handle_request(self, request):
        if (request.url.scheme, request.url.netloc) != (self.origin.scheme, self.origin.netloc):
            raise httpx.ConnectError("Unexpected hub origin", request=request)
        return super().handle_request(request)


@dataclass(frozen=True)
class Config:
    server_url: str
    token: str
    device_id: str
    device_name: str
    reminders_list: str | None
    auth: httpx.Auth | None = field(default=None, compare=False, repr=False)

    @classmethod
    def load(cls, path: Path, *, require_token: bool = True):
        with path.open(encoding="utf-8") as source:
            data = json.load(source)
        if require_token and isinstance(data, dict) and "device_id" not in data:
            legacy = data.get("device_token_scope")
            data["device_id"] = "macbook" if isinstance(legacy, list) and legacy[1:] == ["macbook"] else installation_id(path)
        config = cls.from_data(data, require_token=require_token)
        if not require_token:
            return replace(config, token="")
        return replace(config, auth=StandaloneAuth(config, path, data))

    @classmethod
    def from_data(cls, data, *, require_token: bool = True):
        if not isinstance(data, dict):
            raise ValueError("配置必须是 JSON 对象")

        server_url = data.get("server_url")
        if not isinstance(server_url, str):
            raise ValueError("请设置 server_url")
        url = urlsplit(server_url)
        if (not url.hostname or url.username is not None or url.password is not None
                or url.query or url.fragment or url.path.rstrip("/") or "<" in server_url
                or not 0 < (url.port or 443) < 65536):
            raise ValueError("server_url 必须是无路径和凭证的服务地址")
        if url.scheme != "https" and not (url.scheme == "http" and is_loopback(url.hostname)):
            raise ValueError("server_url 必须使用 HTTPS，本机测试可使用回环 HTTP")

        token = data.get("token", "")
        if not isinstance(token, str) or (token and not re.fullmatch(r"[!-~]+", token)):
            raise ValueError("token 必须是无空白的 ASCII 字符串")
        if token == PLACEHOLDER_TOKEN or (require_token and not token):
            raise ValueError("请设置与 Windows agents.token 相同的 token")

        device_id = data.get("device_id", "macbook")
        device_name = data.get("device_name", "MacBook")
        reminders_list = data.get("reminders_list")
        if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
            raise ValueError("device_id 必须以英文字母或数字开头，只允许英文字母、数字、点、下划线和连字符，最多 64 位")
        if not isinstance(device_name, str) or not 1 <= len(device_name.strip()) <= 200:
            raise ValueError("device_name 必须包含 1–200 个字符")
        if reminders_list is not None and (not isinstance(reminders_list, str) or not reminders_list.strip()):
            raise ValueError("reminders_list 必须是列表名称或 null")
        return cls(server_url.rstrip("/"), token, device_id, device_name.strip(), reminders_list)

    def client(self, timeout: float | httpx.Timeout = 5, *, deadline=None):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token and self.auth is None else {}
        return httpx.Client(
            base_url=self.server_url, headers=headers, auth=self.auth, timeout=timeout,
            transport=HubTransport(httpx.URL(self.server_url), deadline, not self.token and self.auth is None),
            trust_env=False,
        )


class StandaloneAuth(httpx.Auth):
    def __init__(self, config, path, data):
        self.config = config
        self.path = path
        self.lock = Lock()
        self.scope = [config.server_url, config.device_id]
        scope_key = sha256("\n".join(self.scope).encode()).hexdigest()
        self.legacy_credentials = path.with_name(path.name + ".credential")
        self.credentials = path.with_name(path.name + ".credential." + scope_key)
        data = self.read_credentials(data)
        self.pending = None
        self.denied = False
        self.on_revoked = None
        saved = data.get("device_token")
        self.token = (saved if data.get("device_token_scope") == self.scope and isinstance(saved, str)
                      and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", saved) else None)

    def read_credentials(self, fallback):
        scoped = load_state(self.credentials, None)
        if scoped is not None:
            return scoped
        legacy = load_state(self.legacy_credentials, {})
        return legacy if legacy.get("device_token_scope") == self.scope else fallback

    def enroll(self, rejected):
        with self.lock:
            if self.pending:
                self.persist(self.pending)
                return self.token
            if self.denied:
                raise ValueError(t("设备配对需要主机授权"))
            if self.token and self.token != rejected:
                return self.token
            with self.path.open(encoding="utf-8") as source:
                data = json.load(source)
            data.setdefault("device_id", self.config.device_id)
            current = Config.from_data(data)
            if (current.server_url, current.device_id, current.token) != (
                    self.config.server_url, self.config.device_id, self.config.token):
                raise ValueError("Device enrollment settings changed")
            deadline = monotonic() + 5
            with current.client(deadline=deadline) as client, client.stream(
                    "POST", f"/api/agents/{current.device_id}/enroll", headers={"Accept-Encoding": "identity"},
                    json={"kind": "agent", "name": current.device_name}) as reply:
                if reply.status_code in (401, 403):
                    self.denied = True
                    if self.on_revoked:
                        self.on_revoked()
                    if current.device_id == "macbook" and reply.status_code == 401:
                        raise ValueError(t("macbook 配对冲突，请检查每台 Mac 的设备 ID"))
                reply.raise_for_status()
                if reply.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError("Unsupported enrollment response encoding")
                body = bytearray()
                for chunk in reply.iter_bytes():
                    if len(body) + len(chunk) > ENROLL_LIMIT or monotonic() >= deadline:
                        raise ValueError("Enrollment response exceeded its size or time limit")
                    body.extend(chunk)
                document = json.loads(body)
                token = document.get("device_token") if isinstance(document, dict) else None
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
                raise ValueError("Invalid device enrollment response")
            self.pending = token
            self.persist(token)
            return token

    def persist(self, token):
        save_state(self.credentials, {"device_token": token, "device_token_scope": self.scope})
        self.token = token
        self.pending = None

    def sync_auth_flow(self, request):
        token = self.enroll(None) if self.pending or not self.token else self.token
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        pairing = response.headers.get("X-Vitals-Pairing")
        if response.status_code == 403 and pairing == "device_revoked":
            self.denied = True
            if self.on_revoked:
                self.on_revoked()
        if response.status_code == 401 and pairing != "device_not_enrolled":
            saved = self.read_credentials({})
            current = saved.get("device_token")
            if (saved.get("device_token_scope") == self.scope and isinstance(current, str)
                    and current != token and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", current)):
                self.token = current
                request.headers["Authorization"] = f"Bearer {current}"
                yield request
                return
        if (response.status_code == 401 and pairing != "device_not_enrolled"
                and self.config.device_id == "macbook" and request.url.path.startswith("/api/agents/")):
            if self.on_revoked:
                self.on_revoked()
            raise ValueError(t("macbook 配对冲突，请检查每台 Mac 的设备 ID"))
        if response.status_code == 401 and pairing == "device_not_enrolled":
            request.headers["Authorization"] = f"Bearer {self.enroll(token)}"
            yield request


class DesktopAuth(httpx.Auth):
    def __init__(self, token, rejected, revoked=None, stale=None):
        self.stale = stale
        self.revoked = revoked
        self.token = token
        self.rejected = rejected

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        response = yield request
        pairing = response.headers.get("X-Vitals-Pairing")
        if response.status_code == 401 and pairing == "device_not_enrolled":
            self.rejected()
        elif response.status_code == 401 and self.stale and request.url.path.startswith("/api/agents/"):
            self.stale()
        elif self.revoked and response.status_code == 403 and pairing == "device_revoked":
            self.revoked()


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False
