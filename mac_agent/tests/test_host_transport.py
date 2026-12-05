import json
from unittest.mock import Mock

import httpcore
import httpx
import pytest

from mac_agent import api


def test_each_new_connection_checks_dns_but_preserves_hostname_for_tls(monkeypatch):
    answers = iter(["100.64.0.7", "192.0.2.7"])
    resolve = Mock(side_effect=lambda *a, **k: [(0, 0, 0, "", (next(answers), 443))])
    monkeypatch.setattr(api.socket, "getaddrinfo", resolve)
    stream = Mock()
    stream.start_tls.return_value = stream
    stream.get_extra_info.return_value = None
    stream.read.side_effect = [
        b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 0\r\n\r\n",
    ]
    connect = Mock(return_value=stream)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    cfg = api.Config.from_data({"server_url": "https://hub.test", "token": "device"})
    with cfg.client() as client:
        for _ in range(2):
            assert client.get("/api/system/info").status_code == 200
        assert resolve.call_count == 1
        with pytest.raises(httpx.ConnectError, match="Tailscale"):
            client.get("/api/system/info")
    assert resolve.call_count == 2 and connect.call_count == 1
    assert connect.call_args.args[:2] == ("100.64.0.7", 443)
    assert stream.start_tls.call_args.kwargs["server_hostname"] == "hub.test"
    assert any(b"Host: hub.test" in call.args[0] for call in stream.write.call_args_list)


def test_deadline_applies_to_each_partial_read(monkeypatch):
    clock = iter([8, 9, 10])
    monkeypatch.setattr(api, "monotonic", lambda: next(clock))
    stream = Mock()
    timed = api.DeadlineStream(stream, 10)
    timed.read(100, 5)
    timed.read(100, 5)
    with pytest.raises(httpcore.ReadTimeout):
        timed.read(100, 5)
    assert [call.args[1] for call in stream.read.call_args_list] == [2, 1]


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_enrollment_body_is_capped_before_persisting(tmp_path, monkeypatch, encoding):
    path = tmp_path / "settings"
    path.write_text(json.dumps({"server_url": "https://hub.test", "token": "shared"}))
    chunks = []
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            for index in range(10):
                chunks.append(index)
                yield b"x" * 1024

    def client(config, **kwargs):
        def reply(request):
            return httpx.Response(200, headers={"Content-Encoding": encoding}, stream=Body())
        return httpx.Client(base_url=config.server_url, transport=httpx.MockTransport(reply))

    monkeypatch.setattr(api.Config, "client", client)
    with pytest.raises(ValueError):
        api.Config.load(path).auth.enroll(None)
    assert len(chunks) == (5 if encoding == "identity" else 0)
    assert "device_token" not in json.loads(path.read_text())
