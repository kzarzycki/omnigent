"""Real broker, real proxy, real TLS client: a request parks on a card and passes once approved."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from omnigent.inner.egress.ask_owner import HOLD_TIMEOUT_REASON, BrokerEgressAskOwner
from omnigent.inner.egress.proxy import EgressProxy
from omnigent.inner.egress.rules import parse_rules
from tests.inner.egress.test_ask_owner_integration_helpers import (
    get_through,
    start_tls_upstream,
)
from tests.inner.egress.test_proxy import _resolve_to_loopback, ca_paths  # noqa: F401
from tests.server._reauth_test_helper import approval, reauth_proof
from tests.server.helpers import create_test_session
from tests.server.test_approval_egress import (  # noqa: F401
    _PASSWORD,
    _allow_test_origin,
    _build_app,
    _clients,
)

_HOST = "unlisted.example.com"


@pytest.fixture
async def world(tmp_path, ca_paths, monkeypatch):  # noqa: F811
    cert_path, key_path, bundle = ca_paths
    app, broker, headers_for = _build_app(tmp_path)
    monkeypatch.setattr(asyncio.get_event_loop(), "getaddrinfo", _resolve_to_loopback())
    received: list[bytes] = []
    upstream, upstream_port = await start_tls_upstream(cert_path, key_path, _HOST, received)
    proxies: list[EgressProxy] = []
    async with _clients(app, headers_for) as (owner, runner):
        session = await create_test_session(owner, name="sandboxed")
        runner_headers = dict(runner.headers)

        def live_broker() -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://omnigent.example.test",
                headers=runner_headers,
            )

        async def proxy_with_hold(hold_seconds: float, client_factory=live_broker) -> int:
            asker = BrokerEgressAskOwner(
                client_factory=client_factory,
                session_id=session["id"],
                hold_seconds=hold_seconds,
            )
            proxy = EgressProxy(
                parse_rules([f"GET {_HOST}/static/**"]),
                cert_path,
                key_path,
                upstream_ca_bundle=bundle,
                block_private_destinations=False,
                ask_owner=asker,
            )
            proxies.append(proxy)
            return await proxy.start_tcp()

        class World:
            pass

        w = World()
        w.owner, w.broker, w.session_id = owner, broker, session["id"]
        w.bundle, w.upstream_port, w.received = bundle, upstream_port, received
        w.proxy_with_hold = proxy_with_hold

        async def cards() -> list[dict]:
            return (await owner.get("/v1/approvals/requests")).json()["data"]

        async def next_card() -> dict:
            for _ in range(300):
                found = await cards()
                if found:
                    return found[0]
                await asyncio.sleep(0.02)
            raise AssertionError("no card was raised")

        async def decide(card: dict, pattern: str | None = None, *, deny: bool = False):
            if deny:
                return await owner.post(f"/v1/approvals/requests/{card['id']}/deny", json={})
            choice = {
                "duration": card["default_duration"],
                "scope": card["default_scope"],
                "target_pattern": pattern or card["target"],
            }
            proof = await reauth_proof(owner, approval(card["id"], **choice), password=_PASSWORD)
            return await owner.post(
                f"/v1/approvals/requests/{card['id']}/approve",
                json={**choice, "reauth_proof": proof},
            )

        w.cards, w.next_card, w.decide = cards, next_card, decide
        yield w
    for proxy in proxies:
        await proxy.stop()
    upstream.close()
    await upstream.wait_closed()


async def test_request_parks_on_a_card_then_passes_with_the_real_body(world) -> None:
    port = await world.proxy_with_hold(30)
    request = asyncio.create_task(get_through(port, world.upstream_port, world.bundle, _HOST))
    card = await world.next_card()
    assert card["target"] == f"GET {_HOST}/repos/x/y"
    assert card["default_duration"] == "1h" and card["default_scope"] == "session"
    assert not request.done(), "the client's connection is held while the card is pending"
    approved = await world.decide(card, f"GET {_HOST}/*")
    assert approved.status_code == 200, approved.text
    response = await asyncio.wait_for(request, 15)
    assert b"200 OK" in response and response.endswith(b"real")

    # The grant covers any other GET to the host with no new card ...
    again = await get_through(port, world.upstream_port, world.bundle, _HOST, path="/other")
    assert again.endswith(b"real")
    assert await world.cards() == []
    # ... but not another method: that raises its own card (held, then answered).
    post = asyncio.create_task(
        get_through(port, world.upstream_port, world.bundle, _HOST, method="POST", path="/other")
    )
    post_card = await world.next_card()
    assert post_card["target"] == f"POST {_HOST}/other"
    await world.decide(post_card, deny=True)
    refused = await asyncio.wait_for(post, 15)
    assert b"403 Forbidden" in refused and b"Denied by owner" in refused


async def test_hold_timeout_answers_403_and_the_card_stays_for_a_retry(world) -> None:
    port = await world.proxy_with_hold(0.5)
    first = await get_through(port, world.upstream_port, world.bundle, _HOST)
    assert b"403 Forbidden" in first and HOLD_TIMEOUT_REASON.encode() in first
    card = await world.next_card()
    # The owner approves after the client gave up; the retry passes on the grant.
    await world.decide(card)
    retry = await get_through(port, world.upstream_port, world.bundle, _HOST)
    assert retry.endswith(b"real")
    assert world.received == [b"GET /repos/x/y HTTP/1.1\r\n"]


async def test_revoking_the_grant_stops_the_very_next_request(world) -> None:
    port = await world.proxy_with_hold(0.5)
    asked = asyncio.create_task(get_through(port, world.upstream_port, world.bundle, _HOST))
    await world.decide(await world.next_card(), f"GET {_HOST}/*")
    await asked
    assert (await get_through(port, world.upstream_port, world.bundle, _HOST)).endswith(b"real")
    (grant,) = (await world.owner.get("/v1/approvals/grants")).json()["data"]
    await world.owner.delete(f"/v1/approvals/grants/{grant['id']}")
    after = await get_through(port, world.upstream_port, world.bundle, _HOST)
    assert b"403 Forbidden" in after


async def test_a_static_rule_never_raises_a_card(world) -> None:
    port = await world.proxy_with_hold(0.5)
    response = await get_through(
        port, world.upstream_port, world.bundle, _HOST, path="/static/app.js"
    )
    assert response.endswith(b"real")
    assert await world.cards() == []


async def test_broker_unreachable_fails_closed(world) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("broker down")

    def dead() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(down), base_url="https://omnigent.example.test"
        )

    port = await world.proxy_with_hold(5, dead)
    response = await get_through(port, world.upstream_port, world.bundle, _HOST)
    assert b"403 Forbidden" in response and b"approval unavailable" in response
    assert world.received == []
