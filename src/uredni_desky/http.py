"""HTTP client for publishers' servers.

Many Czech public servers send an incomplete certificate chain (no intermediate). Browsers
fetch the missing certificate; Python's default verification does not. `truststore` verifies
through the operating system instead (on macOS it fetches missing intermediates), so those
servers work with full verification.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Iterable
from urllib.parse import urlsplit

import httpx
import truststore

from .sources import USER_AGENT

TIMEOUT = httpx.Timeout(60, connect=20)
# Seconds between requests to one server. Galileo's hosting (1 600 municipal sites) answered
# 2 requests a second for as long as we asked, and shut out a client that kept sending more.
SERVER_INTERVAL = 0.5


class Pace:
    """An httpx request hook: spaces out the requests to each server (servers_of)."""

    def __init__(self, servers: dict[str, str]) -> None:
        self.servers = servers
        self.free_at: dict[str, float] = {}

    async def __call__(self, request: httpx.Request) -> None:
        server = self.servers.get(request.url.host, request.url.host)
        now = asyncio.get_running_loop().time()
        start = max(now, self.free_at.get(server, 0.0))
        self.free_at[server] = start + SERVER_INTERVAL
        await asyncio.sleep(start - now)


def client(max_connections: int = 32, servers: dict[str, str] | None = None
           ) -> httpx.AsyncClient:
    """servers: also keep to the pace a hosting server puts up with."""
    return httpx.AsyncClient(
        follow_redirects=True,
        timeout=TIMEOUT,
        limits=httpx.Limits(max_connections=max_connections),
        headers={"user-agent": USER_AGENT},
        event_hooks={"request": [Pace(servers)] if servers else []},
        verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
    )


async def servers_of(urls: Iterable[str]) -> dict[str, str]:
    """host -> the server group it runs on (its /24 network; the host itself if unknown).

    One company hosts hundreds of municipal sites on a few addresses and stops answering a
    client that opens many connections at once (Galileo's 88.86.102.x), so a limit per host
    name is not enough to be polite."""
    loop = asyncio.get_running_loop()
    limit = asyncio.Semaphore(32)

    async def one(host: str) -> tuple[str, str]:
        async with limit:
            try:
                info = await loop.getaddrinfo(host, 443, family=socket.AF_INET,
                                              type=socket.SOCK_STREAM)
                network = ipaddress.ip_network(f"{info[0][4][0]}/24", strict=False)
                return host, str(network)
            except (OSError, UnicodeError, ValueError, IndexError):
                return host, host

    hosts = {urlsplit(u).hostname or "" for u in urls}
    return dict(await asyncio.gather(*(one(h) for h in hosts)))
