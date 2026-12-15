"""HTTP client for publishers' servers.

Many Czech public servers send an incomplete certificate chain (no intermediate). Browsers
fetch the missing certificate; Python's default verification does not. `truststore` verifies
through the operating system instead (on macOS it fetches missing intermediates), so those
servers work with full verification.
"""

from __future__ import annotations

import ssl

import httpx
import truststore

from .sources import USER_AGENT

TIMEOUT = httpx.Timeout(60, connect=20)


def client(max_connections: int = 32) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=True,
        timeout=TIMEOUT,
        limits=httpx.Limits(max_connections=max_connections),
        headers={"user-agent": USER_AGENT},
        verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
    )
