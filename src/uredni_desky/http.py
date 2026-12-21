"""HTTP client for publishers' servers.

Many Czech public servers send an incomplete certificate chain (no intermediate). Browsers
fetch the missing certificate; Python's default verification does not. `truststore` verifies
through the operating system instead (on macOS it fetches missing intermediates), so those
servers work with full verification.
"""

from __future__ import annotations

import asyncio
import re
import socket
import ssl
from collections.abc import Iterable
from urllib.parse import urlsplit

import httpx
import truststore

from .sources import USER_AGENT

TIMEOUT = httpx.Timeout(60, connect=20)
# Seconds between requests to one server. At two a second, the busiest address of Galileo's
# hosting (380 municipal sites) stopped answering halfway through.
SERVER_INTERVAL = 1.0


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
    """host -> the address of the server it runs on (the host itself if unknown).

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
                return host, info[0][4][0]
            except (OSError, UnicodeError, ValueError, IndexError):
                return host, host

    hosts = {urlsplit(u).hostname or "" for u in urls}
    return dict(await asyncio.gather(*(one(h) for h in hosts)))


def no_answer(e: Exception) -> bool:
    """The server did not take the connection or did not answer: worth another try later,
    unlike a bad certificate or a name that does not exist."""
    if isinstance(e, httpx.ConnectError):
        return not re.search(r"CERTIFICATE|SSL|Name or service|nodename|No address", str(e))
    return isinstance(e, httpx.TimeoutException)
