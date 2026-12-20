"""A wait call that lands while an approve or deny is still being recorded (#3490).

`complete_approve` and `deny` run in a worker thread (`asyncio.to_thread` in the approvals
route), so the event loop keeps answering `GET /approvals/requests/{id}/wait` while the grant
and the audit event are written. A wait in that window must see the request as pending or get
its decision, never "not found": `omnigent-sudo-gate` treats a 404 as final and drops the
owner's approval.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from omnigent.host.osudo.constants import OSUDO_HOST_ID_HEADER, OSUDO_TOKEN_HEADER
from omnigent.server.approval_broker import ApprovalBroker, PendingApprovalRequest
from tests._helpers.polling import poll_until_async
from tests.server._webauthn_test_helper import VirtualPasskey
from tests.server.test_approval_grants import _ORIGIN, _RP_ID, _make_broker
from tests.server.test_approval_sudo import _ORIGIN as _SUDO_ORIGIN
from tests.server.test_approval_sudo import _PASSWORD, _build_app

pytestmark = pytest.mark.asyncio

_holds: list[_Hold] = []


class _Hold:
    """Parks a store call in its worker thread until the test releases it."""

    def __init__(self, fail: BaseException | None = None) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.fail = fail
        _holds.append(self)

    def wrap(self, fn: Callable[..., Any], when: Callable[..., bool] = lambda **_: True):
        def held(*args: Any, **kwargs: Any) -> Any:
            if when(**kwargs):
                self.entered.set()
                assert self.release.wait(5.0), "test never released the held store call"
                if self.fail is not None:
                    raise self.fail
            return fn(*args, **kwargs)

        return held

    async def wait_entered(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, 5.0), "store call was never reached"


@pytest.fixture(autouse=True)
def _release_holds():
    """A failing test still lets its held worker thread finish."""
    yield
    while _holds:
        _holds.pop().release.set()


async def _submit(broker: ApprovalBroker) -> PendingApprovalRequest:
    req, decision = await broker.submit_request(
        user_id="alice",
        action_kind="mcp_tool",
        target="tracker__read_ticket",
        session_id="sess_1",
        host_id="host_alpha",
        harness="claude",
        reason="review ticket",
        timeout_seconds=60.0,
    )
    assert decision is None and req is not None
    return req


def _approve_in_thread(broker: ApprovalBroker, passkey: VirtualPasskey, request_id: str):
    challenge = broker.begin_approve_challenge(
        request_id=request_id,
        user_id="alice",
        duration="once",
        scope="session",
        target_pattern=None,
        origin=_ORIGIN,
        rp_id=_RP_ID,
    )
    assertion = passkey.authenticate(challenge["options"], origin=_ORIGIN)
    return asyncio.create_task(
        asyncio.to_thread(
            broker.complete_approve,
            request_id=request_id,
            user_id="alice",
            challenge_id=challenge["challenge_id"],
            duration="once",
            scope="session",
            credential=assertion,
        )
    )


async def _poll(broker: ApprovalBroker, request_id: str, timeout: float = 0.05):
    return await broker.wait_for_request(
        request_id=request_id, user_id="alice", host_id="host_alpha", timeout_seconds=timeout
    )


async def _park_waiter(broker: ApprovalBroker, request_id: str) -> asyncio.Task:
    """Start a long-poll and let it run up to its await on the request's future."""
    waiter = asyncio.create_task(_poll(broker, request_id, timeout=5.0))
    await asyncio.sleep(0)
    assert not waiter.done(), waiter.exception()
    return waiter


async def test_wait_during_approve_record_sees_pending_then_the_approval(tmp_path) -> None:
    broker, passkey, _clock = _make_broker(tmp_path)
    req = await _submit(broker)
    hold = _Hold()
    broker.store.create_grant = hold.wrap(broker.store.create_grant)

    approve = _approve_in_thread(broker, passkey, req.id)
    await hold.wait_entered()

    # A short poll in the window is told to poll again, not that the request is unknown.
    assert await _poll(broker, req.id) == ("pending", None)
    waiter = await _park_waiter(broker, req.id)

    hold.release.set()
    grant = await approve
    state, decision = await waiter
    assert state == "approved"
    assert decision is not None and decision.approved and decision.grant is not None
    assert decision.grant.id == grant.id
    events = [e.event_type for e in broker.list_audit_events("alice") if e.request_id == req.id]
    assert "grant_used" in events
    assert req.id not in broker._pending


async def test_wait_during_deny_record_sees_pending_then_the_denial(tmp_path) -> None:
    broker, _passkey, _clock = _make_broker(tmp_path)
    req = await _submit(broker)
    hold = _Hold()
    broker.store.append_audit_event = hold.wrap(
        broker.store.append_audit_event, when=lambda **kw: kw.get("event_type") == "denied"
    )

    deny = asyncio.create_task(
        asyncio.to_thread(broker.deny, request_id=req.id, user_id="alice", reason="not now")
    )
    await hold.wait_entered()

    assert await _poll(broker, req.id) == ("pending", None)
    waiter = await _park_waiter(broker, req.id)

    hold.release.set()
    await deny
    state, decision = await waiter
    assert state == "denied"
    assert decision is not None and not decision.approved and decision.reason == "not now"
    assert req.id not in broker._pending


async def test_mint_failure_after_the_transition_gives_a_final_refusal(tmp_path) -> None:
    broker, passkey, _clock = _make_broker(tmp_path)
    req = await _submit(broker)
    hold = _Hold(fail=RuntimeError("store unavailable"))
    broker.store.create_grant = hold.wrap(broker.store.create_grant)

    approve = _approve_in_thread(broker, passkey, req.id)
    await hold.wait_entered()
    waiter = await _park_waiter(broker, req.id)

    hold.release.set()
    with pytest.raises(RuntimeError, match="store unavailable"):
        await approve
    state, decision = await waiter
    assert state == "denied"
    assert decision is not None and not decision.approved
    # A later poll gets the same final answer: not an endless "pending", not a 404.
    assert await _poll(broker, req.id) == (state, decision)
    assert req.id not in broker._pending


async def test_gate_wait_route_during_approve_gets_the_grant(tmp_path) -> None:
    """The gate's HTTP long-poll, issued while the approve route is still recording."""
    app, broker, _host_store, owner_headers = _build_app(tmp_path)
    host_id = uuid.uuid4().hex
    hold = _Hold()
    broker.store.create_grant = hold.wrap(broker.store.create_grant)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_SUDO_ORIGIN) as client:
        token = (
            await client.post(
                f"/v1/hosts/{host_id}/osudo-token",
                json={"name": "example-host"},
                headers=owner_headers,
            )
        ).json()["token"]
        gate_headers = {
            "Origin": _SUDO_ORIGIN,
            OSUDO_HOST_ID_HEADER: host_id,
            OSUDO_TOKEN_HEADER: token,
        }
        submit = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": ["/usr/bin/systemctl", "status", "nginx"],
                "cwd": "/srv/app",
                "caller_uid": 1000,
                "caller_pid": 4321,
                "unattributed": True,
                "request_nonce": uuid.uuid4().hex,
                "argv0_sha256": "b" * 64,
            },
            headers=gate_headers,
        )
        assert submit.status_code == 202, submit.text
        req_id = submit.json()["request_id"]
        wait_url = f"/v1/approvals/requests/{req_id}/wait"

        approve = asyncio.create_task(
            client.post(
                f"/v1/approvals/requests/{req_id}/approve",
                json={"duration": "once", "scope": "host", "password": _PASSWORD},
                headers=owner_headers,
            )
        )
        await hold.wait_entered()

        short = await client.get(wait_url, params={"timeout": 0.1}, headers=gate_headers)
        assert short.status_code == 200, short.text
        assert short.json()["status"] == "pending"

        long_wait = asyncio.create_task(
            client.get(wait_url, params={"timeout": 5.0}, headers=gate_headers)
        )
        await poll_until_async(
            lambda: req_id in broker._pending and bool(broker._pending[req_id].future._callbacks),
            timeout_s=5.0,
            interval_s=0.01,
        )
        hold.release.set()

        approved = await approve
        assert approved.status_code == 200, approved.text
        waited = await long_wait
        assert waited.status_code == 200, waited.text
        body = waited.json()
        assert body["status"] == "approved" and body["approved"] is True
        assert body["grant"]["id"] == approved.json()["grant"]["id"]
        audit = (await client.get("/v1/approvals/audit", headers=owner_headers)).json()["data"]
        assert "grant_used" in [e["event_type"] for e in audit if e["request_id"] == req_id]
