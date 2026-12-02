"""The broker-backed egress asker: protocol, hold, fail-closed rules and process wiring."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from omnigent.inner.egress import ask_owner as ask_owner_module
from omnigent.inner.egress.ask_owner import (
    HOLD_TIMEOUT_REASON,
    BrokerEgressAskOwner,
    egress_ask_owner_for,
    set_egress_ask_owner_provider,
)
from omnigent.inner.egress.controller import start_egress_proxy


def _asker(handler: Callable[[httpx.Request], httpx.Response], **kwargs) -> BrokerEgressAskOwner:
    return BrokerEgressAskOwner(
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://omnigent.test"
        ),
        session_id="conv_1",
        **kwargs,
    )


def _json(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body)


async def test_submit_body_names_the_session_host_and_request() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json(200, {"status": "granted", "approved": True})

    decision = await _asker(handler, host_id="ab" * 16, harness="claude").ask(
        "GET", "api.example.test", "/v1/x?y=1"
    )
    assert decision.allowed is True
    (request,) = seen
    assert request.url.path == "/v1/approvals/egress-requests"
    assert json.loads(request.content) == {
        "method": "GET",
        "host": "api.example.test",
        "path": "/v1/x?y=1",
        "session_id": "conv_1",
        "host_id": "ab" * 16,
        "harness": "claude",
    }


async def test_a_live_grant_answers_at_once_without_polling() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return _json(200, {"status": "granted", "approved": True})

    assert (await _asker(handler).ask("GET", "a.test", "/")).allowed
    assert calls == ["/v1/approvals/egress-requests"]


async def test_pending_card_is_polled_until_the_owner_approves() -> None:
    polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        if request.method == "POST":
            return _json(202, {"request_id": "apr_1", "status": "pending"})
        assert request.url.path == "/v1/approvals/requests/apr_1/wait"
        polls += 1
        if polls < 3:
            return _json(200, {"status": "pending", "approved": False})
        return _json(200, {"status": "approved", "approved": True})

    assert (await _asker(handler).ask("GET", "a.test", "/")).allowed
    assert polls == 3


@pytest.mark.parametrize(
    ("final", "reason"),
    [
        ({"status": "denied", "approved": False, "reason": "Denied by owner"}, "Denied by owner"),
        (
            {"status": "timed_out", "approved": False, "reason": "Approval request timed out"},
            "Approval request timed out",
        ),
        ({"status": "cancelled", "approved": False, "reason": ""}, "cancelled"),
    ],
)
async def test_deny_and_broker_timeout_refuse_with_the_reason(final, reason) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return _json(202, {"request_id": "apr_1", "status": "pending"})
        return _json(200, final)

    decision = await _asker(handler).ask("GET", "a.test", "/")
    assert decision.allowed is False and decision.reason == reason


async def test_a_card_nobody_answers_is_refused_when_the_hold_ends(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return _json(202, {"request_id": "apr_1", "status": "pending"})
        return _json(200, {"status": "pending", "approved": False})

    decision = await _asker(handler, hold_seconds=0.3).ask("GET", "a.test", "/")
    assert decision.allowed is False
    assert decision.reason == HOLD_TIMEOUT_REASON


async def test_no_passkey_or_step_up_method_is_a_refusal_with_the_server_reason() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _json(
            200,
            {"status": "no_passkey", "approved": False, "reason": "Enroll a passkey and retry."},
        )

    decision = await _asker(handler).ask("GET", "a.test", "/")
    assert (decision.allowed, decision.reason) == (False, "Enroll a passkey and retry.")


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 502])
async def test_server_refusals_fail_closed(status) -> None:
    decision = await _asker(lambda request: httpx.Response(status)).ask("GET", "a.test", "/")
    assert decision.allowed is False
    assert str(status) in decision.reason


async def test_pending_without_a_request_id_fails_closed() -> None:
    decision = await _asker(lambda request: _json(202, {"status": "pending"})).ask(
        "GET", "a.test", "/"
    )
    assert decision.allowed is False


async def test_a_lost_poll_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return _json(202, {"request_id": "apr_1", "status": "pending"})
        return httpx.Response(404)

    assert (await _asker(handler).ask("GET", "a.test", "/")).allowed is False


async def test_an_unreachable_server_fails_closed_without_raising() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("broker down")

    decision = await _asker(handler).ask("GET", "a.test", "/")
    assert decision.allowed is False
    assert decision.reason == "approval unavailable: ConnectError"


async def test_a_garbled_answer_fails_closed() -> None:
    decision = await _asker(lambda request: httpx.Response(200, content=b"<html>")).ask(
        "GET", "a.test", "/"
    )
    assert decision.allowed is False


# ── process wiring: off unless a provider is installed ──────────


@pytest.fixture(autouse=True)
def _clear_provider():
    set_egress_ask_owner_provider(None)
    yield
    set_egress_ask_owner_provider(None)


def test_no_provider_never_asks() -> None:
    assert egress_ask_owner_for("conv_1") is None


def test_an_unattributed_proxy_never_asks() -> None:
    set_egress_ask_owner_provider(lambda session_id: object())  # type: ignore[arg-type,return-value]
    assert egress_ask_owner_for(None) is None
    assert egress_ask_owner_for("") is None
    assert egress_ask_owner_for("conv_1") is not None


def test_provider_builds_one_asker_per_session() -> None:
    sessions: list[str | None] = []

    def provider(session_id):
        sessions.append(session_id)
        return _asker(lambda request: httpx.Response(500))

    set_egress_ask_owner_provider(provider)
    egress_ask_owner_for("conv_a")
    egress_ask_owner_for("conv_b")
    assert sessions == ["conv_a", "conv_b"]


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("with_session", [False, True])
def test_start_egress_proxy_wires_the_asker_only_with_provider_and_session(
    tmp_path, monkeypatch, installed, with_session
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(ask_owner_module, "_provider", None)
    if installed:
        set_egress_ask_owner_provider(
            lambda session_id: _asker(lambda request: httpx.Response(500))
        )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    handle = start_egress_proxy(
        rules=["GET allowed.example.com/**"],
        tmpdir=scratch,
        allow_private_destinations=False,
        require_auth=False,
        session_id="conv_1" if with_session else None,
    )
    try:
        asked = handle._proxy._ask_owner is not None
        assert asked is (installed and with_session)
    finally:
        handle.stop()
