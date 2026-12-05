"""Small TLS upstream and MITM client helpers for the ask-owner integration tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

from omnigent.inner.egress.certs import HostCertCache
from tests.inner.egress.test_proxy import _mitm_client_send_inner


async def start_tls_upstream(cert_path: Path, key_path: Path, host: str, received: list[bytes]):
    """A loopback TLS server answering ``real`` and recording each request line."""

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await reader.readline())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\nreal")
        await writer.drain()
        writer.close()

    ctx = HostCertCache(cert_path, key_path).get_ssl_context(host)
    server = await asyncio.start_server(_handle, "127.0.0.1", 0, ssl=ctx)
    return server, server.sockets[0].getsockname()[1]


async def get_through(
    proxy_port: int,
    upstream_port: int,
    bundle: Path,
    host: str,
    *,
    method: str = "GET",
    path: str = "/repos/x/y",
) -> bytes:
    """Send one request through the proxy's TLS interception and return the raw response."""
    request = f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nContent-Length: 0\r\n\r\n"
    return await asyncio.wait_for(
        asyncio.to_thread(
            _mitm_client_send_inner,
            proxy_port,
            f"{host}:{upstream_port}",
            host,
            bundle,
            request.encode(),
        ),
        timeout=30,
    )
