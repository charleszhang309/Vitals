import json
from threading import Event, Thread
from unittest.mock import Mock

import httpcore
import httpx
import pytest

from mac_agent import api


def test_heartbeat_and_sse_share_bounded_dns_workers(monkeypatch):
    release = Event()
    threads = []

    def thread(**kwargs):
        threads.append(Thread(**kwargs))
        return threads[-1]

    def stalled(*args, **kwargs):
        release.wait(2)
        return [(0, 0, 0, "", ("100.64.0.7", 443))]

    dial = Mock()
    monkeypatch.setattr(api, "Thread", thread)
    monkeypatch.setattr(api.socket, "getaddrinfo", stalled)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", dial)
    cfg = api.Config.from_data({"server_url": "https://hub.test", "token": "device"})
    try:
        with cfg.client(timeout=0.03) as heartbeat, cfg.client(timeout=httpx.Timeout(0.03, read=26)) as sse:
            for _ in range(2):
                with pytest.raises(httpx.ConnectTimeout, match="deadline"):
                    heartbeat.post("/api/agents/mac/heartbeat", json={})
                with pytest.raises(httpx.ConnectTimeout, match="deadline"):
                    with sse.stream("GET", "/api/agents/mac/commands/stream"):
                        pytest.fail("connected with DNS still pending")
            with pytest.raises(httpx.ConnectTimeout, match="busy"):
                heartbeat.post("/api/agents/mac/heartbeat", json={})
            assert len(threads) == 4
            dial.assert_not_called()
    finally:
        release.set()
        for worker in threads:
            worker.join(1)


def test_dns_tcp_and_tls_share_one_budget_without_limiting_sse_reads(monkeypatch):
    clock = Mock(return_value=10)
    stream = Mock()

    def resolve(*args, **kwargs):
        clock.return_value = 12
        return [(0, 0, 0, "", ("100.64.0.7", 443))]

    def connect(*args):
        clock.return_value = 13
        return stream

    def secure(**kwargs):
        clock.return_value = 14
        return stream

    def read(*args, **kwargs):
        if clock.return_value == 14:
            clock.return_value = 25
            return b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: 4\r\n\r\n"
        return b":ok\n"

    stream.start_tls.side_effect = secure
    stream.get_extra_info.return_value = None
    stream.read.side_effect = read
    dial = Mock(side_effect=connect)
    monkeypatch.setattr(api, "monotonic", clock)
    monkeypatch.setattr(api.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", dial)
    cfg = api.Config.from_data({"server_url": "https://hub.test", "token": "device"})
    with cfg.client(timeout=httpx.Timeout(5, read=26)) as client:
        with client.stream("GET", "/api/agents/mac/commands/stream") as response:
            assert list(response.iter_lines()) == [":ok"]
    assert dial.call_args.args[2] == 3
    assert stream.start_tls.call_args.kwargs["timeout"] == 2
    assert stream.read.call_args.kwargs["timeout"] == 26


@pytest.mark.parametrize("failure", ["thread", "lookup"])
def test_resolver_errors_release_capacity(monkeypatch, failure):
    monkeypatch.setattr(api, "_resolvers", api.BoundedSemaphore(1))
    if failure == "thread":
        monkeypatch.setattr(api, "Thread", Mock(side_effect=RuntimeError()))
    else:
        monkeypatch.setattr(api.socket, "getaddrinfo", Mock(side_effect=UnicodeError()))
    with pytest.raises(httpcore.ConnectError):
        api.resolve("hub.test", 443, api.monotonic() + 1)
    assert api._resolvers.acquire(blocking=False)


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


def test_tls_timeout_falls_back_before_request_body_is_sent(monkeypatch):
    monkeypatch.setattr(api.socket, "getaddrinfo", lambda *a, **kw: [
        (0, 0, 0, "", (ip, 443)) for ip in ("100.64.0.1", "192.0.2.1", "100.64.0.2")])
    stalled, ready = Mock(), Mock()
    stalled.start_tls.side_effect = httpcore.ConnectTimeout("TLS stalled")
    ready.start_tls.return_value = ready
    ready.get_extra_info.return_value = None
    ready.read.return_value = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
    dial = Mock(side_effect=[stalled, ready])
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", dial)
    cfg = api.Config.from_data({"server_url": "https://hub.test", "token": "shared"})
    with cfg.client(deadline=api.monotonic() + 5) as client:
        assert client.post("/enroll", json={}).status_code == 200
    assert [call.args[0] for call in dial.call_args_list] == ["100.64.0.1", "100.64.0.2"]
    assert 0 < stalled.start_tls.call_args.kwargs["timeout"] <= 2.5
    assert ready.start_tls.call_args.kwargs["server_hostname"] == "hub.test"
    stalled.write.assert_not_called()
    stalled.close.assert_called()
