"""The egress proxy asks the owner about requests no rule allows (``egress_ask_owner``)."""

from __future__ import annotations

import asyncio

import pytest

from omnigent.inner.credential_proxy import CredentialRewriteRule
from omnigent.inner.egress.ask_owner import AskDecision
from omnigent.inner.egress.certs import HostCertCache
from omnigent.inner.egress.proxy import EgressProxy
from omnigent.inner.egress.rules import parse_rules
from tests.inner.egress.test_proxy import (
    _mitm_client_send_inner,
    _resolve_to_loopback,
    _stub_getaddrinfo_to,
    ca_paths,  # noqa: F401 — fixture
)

_HOST = "unlisted.example.com"


class _FakeOwner:
    """A fake approver: records every ask and answers with a fixed decision."""

    def __init__(self, decision: AskDecision | Exception) -> None:
        self.decision = decision
        self.asked: list[tuple[str, str, str]] = []

    async def ask(self, method: str, host: str, path: str) -> AskDecision:
        self.asked.append((method, host, path))
        if isinstance(self.decision, Exception):
            raise self.decision
        return self.decision


async def _upstream(host_cert_paths, received: list[bytes]):
    cert_path, key_path = host_cert_paths

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await reader.readline())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\nreal")
        await writer.drain()
        writer.close()

    ctx = HostCertCache(cert_path, key_path).get_ssl_context(_HOST)
    server = await asyncio.start_server(_handle, "127.0.0.1", 0, ssl=ctx)
    return server, server.sockets[0].getsockname()[1]


async def _get_through(proxy_port, upstream_port, bundle, method="GET", path="/repos/x/y"):
    request = f"{method} {path} HTTP/1.1\r\nHost: {_HOST}\r\nContent-Length: 0\r\n\r\n"
    return await asyncio.wait_for(
        asyncio.to_thread(
            _mitm_client_send_inner,
            proxy_port,
            f"{_HOST}:{upstream_port}",
            _HOST,
            bundle,
            request.encode(),
        ),
        timeout=15,
    )


@pytest.fixture
async def stack(ca_paths, monkeypatch):  # noqa: F811
    """A loopback TLS upstream and a factory for proxies in front of it."""
    cert_path, key_path, bundle = ca_paths
    received: list[bytes] = []
    upstream, upstream_port = await _upstream((cert_path, key_path), received)
    monkeypatch.setattr(asyncio.get_event_loop(), "getaddrinfo", _resolve_to_loopback())
    proxies: list[EgressProxy] = []

    async def make(rules=(), *, ask_owner=None, block_private=False, **kwargs):
        proxy = EgressProxy(
            parse_rules(list(rules)),
            cert_path,
            key_path,
            upstream_ca_bundle=bundle,
            block_private_destinations=block_private,
            ask_owner=ask_owner,
            **kwargs,
        )
        proxies.append(proxy)
        return proxy, await proxy.start_tcp()

    yield make, upstream_port, bundle, received
    for proxy in proxies:
        await proxy.stop()
    upstream.close()
    await upstream.wait_closed()


async def test_unlisted_request_proceeds_when_the_owner_approves(stack) -> None:
    make, upstream_port, bundle, received = stack
    owner = _FakeOwner(AskDecision(True))
    _proxy, port = await make(ask_owner=owner)
    response = await _get_through(port, upstream_port, bundle)
    assert b"200 OK" in response and response.endswith(b"real")
    assert owner.asked == [("GET", _HOST, "/repos/x/y")]
    assert received == [b"GET /repos/x/y HTTP/1.1\r\n"]


@pytest.mark.parametrize(
    "decision",
    [
        AskDecision(False, "Denied by owner"),
        AskDecision(False, "approval requested; retry once the owner approves"),
        AskDecision(False, "Approval request timed out"),
        AskDecision(False, "approval unavailable: ConnectError"),
        RuntimeError("the broker client broke"),
    ],
)
async def test_deny_hold_timeout_broker_down_and_a_raising_asker_all_answer_403(
    stack, decision
) -> None:
    make, upstream_port, bundle, received = stack
    owner = _FakeOwner(decision)
    _proxy, port = await make(ask_owner=owner)
    response = await _get_through(port, upstream_port, bundle)
    assert b"403 Forbidden" in response
    if isinstance(decision, AskDecision):
        assert decision.reason.encode() in response
    assert len(owner.asked) == 1
    assert received == [], "a refused request never reaches the upstream"


async def test_without_an_asker_an_unlisted_host_is_refused_as_before(stack) -> None:
    make, upstream_port, _bundle, _received = stack
    _proxy, port = await make()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"CONNECT {_HOST}:{upstream_port} HTTP/1.1\r\nHost: {_HOST}\r\n\r\n".encode())
    await writer.drain()
    response = await asyncio.wait_for(reader.read(4096), timeout=5)
    writer.close()
    assert b"403 Forbidden" in response and b"not allowed" in response


async def test_a_static_rule_wins_and_never_asks(stack) -> None:
    make, upstream_port, bundle, _received = stack
    owner = _FakeOwner(AskDecision(False, "should not be asked"))
    _proxy, port = await make([f"GET {_HOST}/repos/**"], ask_owner=owner)
    response = await _get_through(port, upstream_port, bundle)
    assert b"200 OK" in response
    assert owner.asked == []
    # A request the rule does not cover (another method) is asked about.
    other = await _get_through(port, upstream_port, bundle, method="POST", path="/repos/x/y")
    assert b"403 Forbidden" in other
    assert owner.asked == [("POST", _HOST, "/repos/x/y")]


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "100.100.100.200"]
)
async def test_destination_guard_runs_first_so_private_hosts_raise_no_card(
    ca_paths,  # noqa: F811
    monkeypatch,
    address,
) -> None:
    cert_path, key_path, _bundle = ca_paths
    owner = _FakeOwner(AskDecision(True))
    proxy = EgressProxy(parse_rules([]), cert_path, key_path, ask_owner=owner)
    port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_event_loop(), "getaddrinfo", _stub_getaddrinfo_to(address))
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT rebinding.example.com:443 HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        connect = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()
        # Plain HTTP to the same destination.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"GET http://rebinding.example.com/ HTTP/1.1\r\nHost: rebinding.example.com\r\n\r\n"
        )
        await writer.drain()
        plain = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()
    finally:
        await proxy.stop()
    assert b"403 Forbidden" in connect
    assert b"403 Forbidden" in plain
    assert owner.asked == []


async def test_credential_bound_host_stays_a_hard_denial(ca_paths, monkeypatch) -> None:  # noqa: F811
    cert_path, key_path, _bundle = ca_paths
    owner = _FakeOwner(AskDecision(True))
    proxy = EgressProxy(
        parse_rules([]),
        cert_path,
        key_path,
        ask_owner=owner,
        credential_rewrites=[
            CredentialRewriteRule(
                host="api.github.com", scheme="token", secret_provider=lambda: "secret"
            )
        ],
    )
    port = await proxy.start_tcp()
    monkeypatch.setattr(
        asyncio.get_event_loop(), "getaddrinfo", _stub_getaddrinfo_to("93.184.216.34")
    )
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT api.github.com:443 HTTP/1.1\r\nHost: api.github.com\r\n\r\n")
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()
    finally:
        await proxy.stop()
    assert b"403 Forbidden" in response
    assert owner.asked == []


async def test_plain_http_asks_after_the_destination_guard(stack) -> None:
    make, _upstream_port, _bundle, _received = stack
    owner = _FakeOwner(AskDecision(False, "Denied by owner"))
    _proxy, port = await make(ask_owner=owner)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"GET http://{_HOST}:80/a?b=1 HTTP/1.1\r\nHost: {_HOST}\r\n\r\n".encode())
    await writer.drain()
    response = await asyncio.wait_for(reader.read(4096), timeout=5)
    writer.close()
    assert b"403 Forbidden" in response and b"Denied by owner" in response
    assert owner.asked == [("GET", _HOST, "/a?b=1")]
