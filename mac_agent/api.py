"""Local configuration and the HTTPS connection shared by the two CLIs."""

from dataclasses import dataclass, field, replace
from ipaddress import ip_address, ip_network
import json
from pathlib import Path
import re
import socket
import ssl
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import httpx
import httpcore
import truststore
from .state import save_state

CONFIG_PATH = Path(__file__).with_name("config.json")
DEVICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PLACEHOLDER_TOKEN = "replace-with-windows-agents-token"
TAILNET = (ip_network("100.64.0.0/10"), ip_network("fd7a:115c:a1e0::/48"))
ENROLL_LIMIT = 4096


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


class TailnetBackend(httpcore.SyncBackend):
    def __init__(self, origin, deadline=None, allow_loopback=False):
        self.origin = origin
        self.deadline = deadline
        self.local = allow_loopback and origin.scheme == "http" and is_loopback(origin.host)

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if (host != self.origin.host or port != (self.origin.port or (80 if self.local else 443))
                or not self.local and self.origin.scheme != "https"):
            raise httpcore.ConnectError("Device connections require the configured Tailscale HTTPS origin")
        try:
            rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as error:
            raise httpcore.ConnectError(str(error)) from error
        for _, _, _, _, address in rows:
            ip = ip_address(address[0])
            if (ip.is_loopback if self.local else any(ip in net for net in TAILNET)):
                # Only the socket destination changes. HTTP Host and TLS SNI
                # and certificate verification retain the pool's original hostname.
                if self.deadline is not None:
                    remaining = self.deadline - monotonic()
                    if remaining <= 0:
                        raise httpcore.ConnectTimeout("Enrollment deadline exceeded")
                    timeout = min(timeout, remaining) if timeout is not None else remaining
                stream = super().connect_tcp(str(ip), port, timeout, local_address, socket_options)
                return DeadlineStream(stream, self.deadline) if self.deadline is not None else stream
        raise httpcore.ConnectError("No Tailscale address for the configured hub")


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
        saved = data.get("device_token")
        self.token = (saved if data.get("device_token_scope") == self.scope and isinstance(saved, str)
                      and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", saved) else None)

    def enroll(self, rejected):
        with self.lock:
            if self.token and self.token != rejected:
                return self.token
            with self.path.open(encoding="utf-8") as source:
                data = json.load(source)
            current = Config.from_data(data)
            if (current.server_url, current.device_id, current.token) != (
                    self.config.server_url, self.config.device_id, self.config.token):
                raise ValueError("Device enrollment settings changed")
            deadline = monotonic() + 5
            with current.client(deadline=deadline) as client, client.stream(
                    "POST", f"/api/agents/{current.device_id}/enroll", headers={"Accept-Encoding": "identity"},
                    json={"kind": "agent", "name": current.device_name}) as reply:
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
            data.update(device_token=token, device_token_scope=self.scope)
            save_state(self.path, data)
            self.token = token
            return token

    def sync_auth_flow(self, request):
        token = self.token or self.enroll(None)
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            request.headers["Authorization"] = f"Bearer {self.enroll(token)}"
            yield request


class DesktopAuth(httpx.Auth):
    def __init__(self, token, rejected):
        self.token = token
        self.rejected = rejected

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        response = yield request
        if response.status_code == 401:
            self.rejected()


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False
