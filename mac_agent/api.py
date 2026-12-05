"""Local configuration and the HTTPS connection shared by the two CLIs."""

from dataclasses import dataclass, field, replace
from ipaddress import ip_address, ip_network
import json
from pathlib import Path
import re
import socket
import ssl
from threading import Lock
from urllib.parse import urlsplit

import httpx
import truststore
from .state import save_state

CONFIG_PATH = Path(__file__).with_name("config.json")
DEVICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PLACEHOLDER_TOKEN = "replace-with-windows-agents-token"
TAILNET = (ip_network("100.64.0.0/10"), ip_network("fd7a:115c:a1e0::/48"))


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

    def client(self, timeout: float | httpx.Timeout = 5):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token and self.auth is None else {}
        return httpx.Client(
            base_url=self.server_url, headers=headers, auth=self.auth, timeout=timeout,
            verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT), trust_env=False,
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
            with current.client() as client:
                origin = httpx.URL(current.server_url)
                addresses = socket.getaddrinfo(origin.host, origin.port or 443, type=socket.SOCK_STREAM)
                ip = next((row[4][0] for row in addresses if any(ip_address(row[4][0]) in net for net in TAILNET)), None)
                if not ip or origin.scheme != "https":
                    raise ValueError("Device enrollment requires a Tailscale HTTPS address")
                url = origin.copy_with(host=ip, path=f"/api/agents/{current.device_id}/enroll")
                reply = client.post(url, headers={"Host": origin.netloc.decode("ascii")},
                                    extensions={"sni_hostname": origin.host},
                                    json={"kind": "agent", "name": current.device_name})
                reply.raise_for_status()
                token = reply.json()["device_token"]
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
