"""Reconcile the hub's verified direct listeners on its Uvicorn event loop."""

import asyncio
import ipaddress
import logging
import socket
from time import monotonic


def configure_socket(listener, address):
    if listener.family == socket.AF_INET6:
        listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    option = getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR)
    listener.setsockopt(socket.SOL_SOCKET, option, 1)
    listener.bind(address)
    listener.listen()


class TailnetListeners:
    def __init__(self, port, discover, select, allowed, initial):
        self.port = port
        self.discover = discover
        self.select = select
        self.allowed = allowed
        self.wanted = initial
        self.servers = {}
        self.retry = None
        self.lock = asyncio.Lock()
        self.latest = 0
        self.closed = False

    def start(self, hub, sockets):
        self.hub = hub
        self.servers = {sock.getsockname()[0]: server for sock, server in zip(sockets, hub.servers)
                        if sock.getsockname()[0] in self.allowed}
        self.schedule_retry(self.wanted)

    def schedule_retry(self, wanted):
        if self.closed:
            return
        if wanted and self.allowed == wanted:
            if self.retry is not None and self.retry is not asyncio.current_task():
                self.retry.cancel()
                self.retry = None
            return
        if self.retry is None or self.retry.done():
            self.retry = asyncio.create_task(self.retry_unbound(), name="tailnet-listener-retry")

    async def retry_unbound(self):
        delay = 5
        while True:
            await asyncio.sleep(delay)
            sampled = monotonic()
            addresses = await asyncio.to_thread(self.discover)
            await self.refresh(addresses, sampled)
            if self.closed or (self.allowed and self.wanted == self.allowed):
                return
            delay = min(60, delay * 2)

    async def refresh(self, addresses, sampled):
        async with self.lock:
            if self.closed or sampled < self.latest:
                return
            self.latest = sampled
            wanted = self.wanted = self.select(addresses)
            for address in self.allowed - wanted:
                self.allowed.remove(address)
                self.servers.pop(address).close()
            # An on-demand status request can be cancelled while opening a socket.
            self.schedule_retry(wanted)
            for address in sorted(wanted - self.allowed):
                try:
                    server = await self.bind(address)
                except OSError as error:
                    logging.getLogger(__name__).debug("Tailscale listener unavailable: %s", error)
                    continue
                self.servers[address] = server
                self.allowed.add(address)
            self.schedule_retry(wanted)

    async def bind(self, address):
        hub = self.hub
        family = socket.AF_INET6 if ipaddress.ip_address(address).version == 6 else socket.AF_INET
        listener = socket.socket(family, socket.SOCK_STREAM)
        try:
            configure_socket(listener, (address, self.port))

            def protocol():
                return hub.config.http_protocol_class(config=hub.config, server_state=hub.server_state,
                                                      app_state=hub.lifespan.state)

            return await asyncio.get_running_loop().create_server(protocol, sock=listener,
                                                                  ssl=hub.config.ssl, backlog=hub.config.backlog)
        except BaseException:
            listener.close()
            raise

    async def stop(self):
        self.closed = True
        if self.retry is not None:
            self.retry.cancel()
            await asyncio.gather(self.retry, return_exceptions=True)
        async with self.lock:
            self.allowed.clear()
            for server in self.servers.values():
                server.close()
            self.servers.clear()
