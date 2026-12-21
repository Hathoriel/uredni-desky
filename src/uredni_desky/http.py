"""HTTP client for publishers' servers.

Many Czech public servers send an incomplete certificate chain (no intermediate). Browsers
fetch the missing certificate; Python's default verification does not. `truststore` verifies
through the operating system, which on macOS fetches missing intermediates, but on Linux it
uses OpenSSL, which does not. So when verification fails for a missing issuer, the transports
here fetch the intermediate from the "CA Issuers" address in the server's certificate
(Authority Information Access), add it to the shared context and connect again with full
verification: the added certificate only helps build the chain, which must still end at a
system root, with the right host name and dates.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import ssl
import threading
from urllib.parse import urlsplit

import httpx
import truststore

from .sources import USER_AGENT

TIMEOUT = httpx.Timeout(60, connect=20)
ISSUER_TIMEOUT = 5
ISSUER_MAX_BYTES = 64_000
_UNABLE_TO_GET_ISSUER_LOCALLY = 20  # X509_V_ERR_UNABLE_TO_GET_ISSUER_CERT_LOCALLY
# OID 1.3.6.1.5.5.7.48.2 (id-ad-caIssuers), then a URI: [6] IA5String of one-byte length
_CA_ISSUERS = re.compile(re.escape(bytes.fromhex("06082b06010505073002")) + rb"\x86(\x81.|[\x00-\x7f])",
                         re.S)

_context: ssl.SSLContext | None = None
_issuers: dict[str, bytes | None] = {}  # CA Issuers URL -> DER certificate (None: unusable)
_lock = threading.Lock()


def _system_context() -> ssl.SSLContext:
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def ssl_context() -> ssl.SSLContext:
    """The context shared by all clients: system roots plus the intermediates fetched so far."""
    global _context
    with _lock:
        if _context is None:
            _context = _system_context()
            # a fetched intermediate must never end the chain on its own
            _context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
        return _context


def _missing_issuer(exc: BaseException | None) -> bool:
    for _ in range(10):
        if exc is None:
            return False
        if isinstance(exc, ssl.SSLCertVerificationError):
            return exc.verify_code == _UNABLE_TO_GET_ISSUER_LOCALLY
        exc = exc.__cause__ or exc.__context__
    return False


def _issuer_urls(der: bytes) -> list[str]:
    """CA Issuers addresses from the Authority Information Access of a DER certificate."""
    urls = []
    for m in _CA_ISSUERS.finditer(der):
        length = m.group(1)[-1]
        urls.append(der[m.end():m.end() + length].decode("ascii", "replace"))
    return urls


def _peer_certificate(host: str, port: int) -> bytes:
    """The server's own certificate, read without verification; no content is fetched."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=ISSUER_TIMEOUT) as sock, \
            ctx.wrap_socket(sock, server_hostname=host) as tls:
        return tls.getpeercert(binary_form=True) or b""


def _download(url: str) -> bytes | None:
    """A DER certificate from a CA Issuers address. The address comes from a foreign server:
    only http(s) to public addresses, a short timeout and a small size cap."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        port = parts.port or (443 if parts.scheme == "https" else 80)
        infos = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
        if not infos or not all(ipaddress.ip_address(i[4][0]).is_global for i in infos):
            return None
        with httpx.Client(timeout=ISSUER_TIMEOUT, headers={"user-agent": USER_AGENT},
                          verify=_system_context()) as http, http.stream("GET", url) as r:
            if r.status_code != 200:
                return None
            data = b""
            for chunk in r.iter_bytes():
                data += chunk
                if len(data) > ISSUER_MAX_BYTES:
                    return None
        if data.startswith(b"-----BEGIN"):
            data = ssl.PEM_cert_to_DER_cert(data.decode("ascii"))
        return data
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        return None


def complete_chain(host: str, port: int) -> bool:
    """Add the missing intermediate of host's certificate to the shared context. True when a
    usable one is known, so connecting again may succeed."""
    try:
        leaf = _peer_certificate(host, port)
    except (OSError, ValueError):
        return False
    found = False
    for url in _issuer_urls(leaf):
        with _lock:
            known = url in _issuers
            der = _issuers.get(url)
        if not known:
            der = _download(url)
            if der:
                try:
                    ssl_context().load_verify_locations(cadata=der)
                except ssl.SSLError:
                    der = None
            with _lock:
                _issuers[url] = der
        found = found or bool(der)
    return found


class _Transport(httpx.HTTPTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return super().handle_request(request)
        except httpx.ConnectError as e:
            if not (_missing_issuer(e)
                    and complete_chain(request.url.host, request.url.port or 443)):
                raise
        return super().handle_request(request)


class _AsyncTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await super().handle_async_request(request)
        except httpx.ConnectError as e:
            if not (_missing_issuer(e) and await asyncio.to_thread(
                    complete_chain, request.url.host, request.url.port or 443)):
                raise
        return await super().handle_async_request(request)


def client(max_connections: int = 32) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=True,
        timeout=TIMEOUT,
        headers={"user-agent": USER_AGENT},
        transport=_AsyncTransport(verify=ssl_context(),
                                  limits=httpx.Limits(max_connections=max_connections)),
    )


def sync_client(timeout: httpx.Timeout = TIMEOUT) -> httpx.Client:
    return httpx.Client(
        follow_redirects=True,
        timeout=timeout,
        headers={"user-agent": USER_AGENT},
        transport=_Transport(verify=ssl_context()),
    )
