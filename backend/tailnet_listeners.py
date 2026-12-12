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
        self.observed = None
        self.interfaces = None
        self.recheck = None
        self.changed = asyncio.Event()
        self.hub = None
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

    def observe_interfaces(self, interfaces):
        # Both hub samplers reuse their interface list between detail samples.
        # A change is only a hint: only Tailscale status can authorize a bind.
        if self.closed or self.hub is None or interfaces is self.interfaces:
            return
        previous = self.interfaces
        self.interfaces = interfaces
        if interfaces == previous:
            return
        observed = self.select([ip for interface in interfaces for ip in interface["addresses"]])
        if observed == self.observed:
            return
        self.observed = observed
        if self.recheck is not None and not self.recheck.done():
            self.changed.set()
        elif observed != self.wanted:
            self.recheck = asyncio.create_task(self.verify_change(), name="tailnet-listener-change")

    async def verify_change(self):
        while not self.closed:
            self.changed.clear()
            # Status may still list the fully bound old address. Give each
            # distinct interface change a finite window to catch up.
            for delay in (0, 2, 5, 15, 30):
                if delay:
                    try:
                        await asyncio.wait_for(self.changed.wait(), delay)
                    except asyncio.TimeoutError:
                        pass
                if self.changed.is_set():
                    break
                if self.observed == self.wanted:
                    return
                sampled = monotonic()
                addresses = await asyncio.to_thread(self.discover)
                if self.changed.is_set():
                    break
                await self.refresh(addresses, sampled)
                if self.changed.is_set():
                    break
                if self.observed == self.wanted:
                    return
            else:
                return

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
        tasks = [task for task in (self.retry, self.recheck) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with self.lock:
            self.allowed.clear()
            for server in self.servers.values():
                server.close()
            self.servers.clear()
