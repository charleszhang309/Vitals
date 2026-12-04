"""Destination policy and pinned connections for Deck webhooks."""

import asyncio
import ipaddress
import socket

import httpx
import psutil


BLOCKED = "Deck Webhook 无法访问本机或局域网地址"
UNRESOLVED = "无法解析 Deck Webhook 地址"


class BlockedDestination(ValueError):
    pass


class UnresolvedDestination(OSError):
    pass


def normalized_address(value):
    address = ipaddress.ip_address(value.split("%", 1)[0])
    return getattr(address, "ipv4_mapped", None) or address


def listener_addresses(port, listeners):
    hosts = {host for host, listener_port in listeners if listener_port == port}
    addresses = {normalized_address(host) for host in hosts if host != "localhost"}
    if any(address.is_unspecified for address in addresses):
        addresses.update(normalized_address(entry.address)
                         for entries in psutil.net_if_addrs().values() for entry in entries
                         if entry.family in (socket.AF_INET, socket.AF_INET6))
    return addresses


async def destinations(url, allow_local, listeners):
    # Resolve once per action. The HTTP client will receive only these numeric addresses.
    port = url.port or (443 if url.scheme == "https" else 80)
    try:
        ipaddress.ip_address(url.host)
    except ValueError:
        try:
            async with asyncio.timeout(2):
                answers = await asyncio.get_running_loop().getaddrinfo(url.raw_host.decode("ascii"), port,
                                                                        type=socket.SOCK_STREAM)
        except (OSError, TimeoutError):
            raise UnresolvedDestination from None
        addresses = tuple(dict.fromkeys(
            f"{addr[0]}%{addr[3]}" if family == socket.AF_INET6 and addr[3] and "%" not in addr[0] else addr[0]
            for family, _, _, _, addr in answers if family in (socket.AF_INET, socket.AF_INET6)
        ))
    else:
        addresses = (url.host,)
    if not addresses:
        raise UnresolvedDestination
    local = listener_addresses(port, listeners) if not allow_local else set()
    for value in addresses:
        address = normalized_address(value)
        restricted = (not address.is_global or address.is_reserved or getattr(address, "is_site_local", False)
                      or address in local)
        if (address.is_unspecified or address.is_multicast
                or (not allow_local and restricted)):
            raise BlockedDestination
    return addresses


async def destination_warning(entry, listeners):
    if not entry.url:
        return None
    try:
        await destinations(httpx.URL(str(entry.url)), entry.allow_local, listeners)
    except BlockedDestination:
        return BLOCKED
    except (OSError, TimeoutError):
        return UNRESOLVED
    return None


async def send(entry, listeners, **kwargs):
    url = httpx.URL(str(entry.url))
    async with asyncio.timeout(5):
        addresses = await destinations(url, entry.allow_local, listeners)
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            for index, address in enumerate(addresses):
                try:
                    # Keep the original HTTP authority and TLS certificate name when dialing the IP.
                    async with client.stream(entry.method, url.copy_with(host=address),
                                             headers={"Host": url.netloc},
                                             extensions={"sni_hostname": url.raw_host.decode("ascii")},
                                             follow_redirects=False, **kwargs) as response:
                        response.raise_for_status()
                    return
                except httpx.ConnectError:
                    if index == len(addresses) - 1:
                        raise
