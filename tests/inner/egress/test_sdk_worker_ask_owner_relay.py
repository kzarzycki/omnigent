"""Tests for the runner-to-harness egress ask-owner relay for Claude and Codex SDK workers.

Covers:
- TurnContext / HarnessApp SSE + inbound event round-trip (allow, deny, stale id, timeout, cancel).
- ExecutorAdapter cross-thread RelayedEgressAskOwner bridge (egress-proxy thread -> harness loop).
- Runner relay (relay_egress_ask_owner) allow, deny, disabled, and error fail-closed paths.
- End-to-end proxy -> cross-thread relay -> runner relay -> BrokerEgressAskOwner (allow, lease,
  deny, timeout).
- Claude SDK worker (_ClaudeRelay model-host protection, prepare_claude_cli_path,
  claude_sdk_harness flag on/off) and Codex SDK worker (prepare_codex_worker, codex_harness
  flag on/off).
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from omnigent.inner import claude_sdk_harness, codex_harness
from omnigent.inner.claude_model_access import ClaudeModelAccess
from omnigent.inner.claude_sdk_executor import prepare_claude_cli_path
from omnigent.inner.codex_worker import prepare_codex_worker
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.egress.ask_owner import (
    HOLD_TIMEOUT_REASON,
    AskDecision,
    BrokerEgressAskOwner,
    set_egress_ask_owner_provider,
)
from omnigent.inner.egress.certs import HostCertCache
from omnigent.inner.egress.controller import start_egress_proxy
from omnigent.inner.egress.proxy import EgressProxy
from omnigent.inner.egress.rules import parse_rules
from omnigent.inner.executor import (
    Executor,
    ExecutorConfig,
    Message,
    ToolSpec,
    TurnComplete,
)
from omnigent.runner.egress_ask_relay import relay_egress_ask_owner
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter, RelayedEgressAskOwner
from omnigent.runtime.harnesses._scaffold import (
    EgressAskOwnerDecisionEvent,
    HarnessApp,
    TurnContext,
)
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.server.schemas import (
    CreateResponseRequest,
    EgressAskOwnerRequestEvent,
    HarnessStreamEvent,
)
from tests.inner.egress.test_proxy import (
    _mitm_client_send_inner,
    _resolve_to_loopback,
    ca_paths,  # noqa: F401 — pytest fixture
)

_HOST = "unlisted.example.com"
_MODEL_HOST = "model.example.com"


@pytest.fixture(autouse=True)
def _reset_provider():
    set_egress_ask_owner_provider(None)
    yield
    set_egress_ask_owner_provider(None)


def _make_turn_ctx() -> TurnContext:
    queue: asyncio.Queue[HarnessStreamEvent | None] = asyncio.Queue()
    return TurnContext(
        response_id="resp_egress_001",
        event_queue=queue,
        cancelled=asyncio.Event(),
    )


# ── Scaffold / TurnContext round-trip ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_turn_context_ask_egress_owner_allow_and_deny() -> None:
    ctx = _make_turn_ctx()

    allow_task = asyncio.create_task(
        ctx.ask_egress_owner("egress_ask_1", "GET", _HOST, "/v1/items")
    )
    await asyncio.sleep(0)
    assert ctx._pending_human_waits == 1

    emitted = ctx._event_queue.get_nowait()
    assert isinstance(emitted, EgressAskOwnerRequestEvent)
    assert emitted.type == "egress_ask_owner.requested"
    assert emitted.request_id == "egress_ask_1"
    assert emitted.method == "GET"
    assert emitted.host == _HOST
    assert emitted.path == "/v1/items"

    # Unknown id is a silent no-op.
    assert ctx._complete_egress_ask("egress_ask_unknown", AskDecision(True)) is False
    assert not allow_task.done()

    assert ctx._complete_egress_ask("egress_ask_1", AskDecision(True)) is True
    assert await asyncio.wait_for(allow_task, timeout=2.0) == AskDecision(True)
    assert ctx._pending_human_waits == 0
    assert not ctx._pending_egress_asks

    deny_task = asyncio.create_task(
        ctx.ask_egress_owner("egress_ask_2", "POST", _HOST, "/v1/items")
    )
    await asyncio.sleep(0)
    assert ctx._complete_egress_ask("egress_ask_2", AskDecision(False, "Denied by owner")) is True
    assert await asyncio.wait_for(deny_task, timeout=2.0) == AskDecision(False, "Denied by owner")


@pytest.mark.asyncio
async def test_turn_context_ask_egress_owner_timeout_fails_closed() -> None:
    ctx = _make_turn_ctx()
    decision = await ctx.ask_egress_owner(
        "egress_ask_timeout", "GET", _HOST, "/slow", timeout_seconds=0.05
    )
    assert decision == AskDecision(False, HOLD_TIMEOUT_REASON)
    assert ctx._pending_human_waits == 0
    assert not ctx._pending_egress_asks


@pytest.mark.asyncio
async def test_cancel_pending_cancels_egress_asks() -> None:
    ctx = _make_turn_ctx()
    task = asyncio.create_task(ctx.ask_egress_owner("egress_ask_cancel", "GET", _HOST, "/"))
    await asyncio.sleep(0)
    ctx._cancel_pending()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2.0)
    assert ctx._pending_human_waits == 0
    assert not ctx._pending_egress_asks


@pytest.mark.asyncio
async def test_harness_app_events_endpoint_delivers_egress_decision() -> None:
    class _App(HarnessApp):
        async def run_turn(self, request: CreateResponseRequest, ctx: TurnContext) -> None:
            raise NotImplementedError

    app = _App()
    ctx = _make_turn_ctx()
    app._in_flight["resp_egress_001"] = ctx

    task = asyncio.create_task(ctx.ask_egress_owner("egress_ask_http", "GET", _HOST, "/ok"))
    await asyncio.sleep(0)

    fastapi_app = app.build()
    fastapi_app.state.conversation_id = "conv_1"
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://harness") as client:
        resp = await client.post(
            "/v1/sessions/conv_1/events",
            json=EgressAskOwnerDecisionEvent(
                type="egress_ask_owner_decision",
                request_id="egress_ask_http",
                allowed=True,
                reason="",
            ).model_dump(),
        )
        assert resp.status_code == 204

        stale = await client.post(
            "/v1/sessions/conv_1/events",
            json={
                "type": "egress_ask_owner_decision",
                "request_id": "egress_ask_stale",
                "allowed": False,
                "reason": "late",
            },
        )
        assert stale.status_code == 204

    assert await asyncio.wait_for(task, timeout=2.0) == AskDecision(True)


# ── ExecutorAdapter cross-thread bridge ───────────────────────────────────────


class _StubExecutor(Executor):
    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ):
        yield TurnComplete(result="ok")


@pytest.mark.asyncio
async def test_relayed_egress_ask_owner_bridges_from_proxy_thread() -> None:
    adapter = ExecutorAdapter(executor_factory=_StubExecutor)
    ctx = _make_turn_ctx()
    adapter._loop = asyncio.get_running_loop()
    adapter._current_ctx = ctx
    bridge = adapter.egress_ask_owner_bridge()
    assert isinstance(bridge, RelayedEgressAskOwner)

    results: list[AskDecision] = []

    def _proxy_thread() -> None:
        loop = asyncio.new_event_loop()
        try:
            results.append(loop.run_until_complete(bridge.ask("GET", _HOST, "/from-thread")))
        finally:
            loop.close()

    thread = threading.Thread(target=_proxy_thread, daemon=True)
    thread.start()

    emitted = await asyncio.wait_for(ctx._event_queue.get(), timeout=2.0)
    assert isinstance(emitted, EgressAskOwnerRequestEvent)
    assert (emitted.method, emitted.host, emitted.path) == ("GET", _HOST, "/from-thread")
    assert ctx._complete_egress_ask(emitted.request_id, AskDecision(True)) is True

    await asyncio.to_thread(thread.join, 2.0)
    assert results == [AskDecision(True)]


@pytest.mark.asyncio
async def test_relayed_egress_ask_owner_fails_closed_without_loop_or_turn() -> None:
    adapter = ExecutorAdapter(executor_factory=_StubExecutor)
    bridge = adapter.egress_ask_owner_bridge()

    # No loop captured yet.
    assert await bridge.ask("GET", _HOST, "/no-loop") == AskDecision(False, "approval unavailable")

    # Loop captured, but no active turn.
    adapter._loop = asyncio.get_running_loop()
    adapter._current_ctx = None
    assert await bridge.ask("GET", _HOST, "/no-turn") == AskDecision(False, "no active turn")


# ── Runner relay ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_runner_relay_egress_ask_owner_allow_deny_disabled_and_error() -> None:
    posted: list[tuple[str, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        posted.append((request.url.path, json.loads(request.content)))
        return httpx.Response(204)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), base_url="http://harness"
    ) as harness_client:
        # 1. Disabled (no provider) -> fail closed immediately.
        await relay_egress_ask_owner(
            harness_client=harness_client,
            conversation_id="conv_1",
            request_id="req_disabled",
            method="GET",
            host=_HOST,
            path="/a",
        )
        assert posted[-1] == (
            "/v1/sessions/conv_1/events",
            {
                "type": "egress_ask_owner_decision",
                "request_id": "req_disabled",
                "allowed": False,
                "reason": "egress ask-owner disabled",
            },
        )

        # 2. Allow decision.
        class _FixedAsker:
            def __init__(self, decision: AskDecision | Exception) -> None:
                self._decision = decision

            async def ask(self, method: str, host: str, path: str) -> AskDecision:
                if isinstance(self._decision, Exception):
                    raise self._decision
                return self._decision

        set_egress_ask_owner_provider(lambda _sid: _FixedAsker(AskDecision(True)))
        await relay_egress_ask_owner(
            harness_client=harness_client,
            conversation_id="conv_1",
            request_id="req_allow",
            method="GET",
            host=_HOST,
            path="/b",
        )
        assert posted[-1][1] == {
            "type": "egress_ask_owner_decision",
            "request_id": "req_allow",
            "allowed": True,
            "reason": "",
        }

        # 3. Deny decision.
        set_egress_ask_owner_provider(
            lambda _sid: _FixedAsker(AskDecision(False, "Denied by owner"))
        )
        await relay_egress_ask_owner(
            harness_client=harness_client,
            conversation_id="conv_1",
            request_id="req_deny",
            method="POST",
            host=_HOST,
            path="/c",
        )
        assert posted[-1][1] == {
            "type": "egress_ask_owner_decision",
            "request_id": "req_deny",
            "allowed": False,
            "reason": "Denied by owner",
        }

        # 4. Raising asker -> fail closed.
        set_egress_ask_owner_provider(lambda _sid: _FixedAsker(RuntimeError("boom")))
        await relay_egress_ask_owner(
            harness_client=harness_client,
            conversation_id="conv_1",
            request_id="req_err",
            method="GET",
            host=_HOST,
            path="/d",
        )
        assert posted[-1][1]["allowed"] is False
        assert "RuntimeError" in posted[-1][1]["reason"]


# ── End-to-end: proxy -> RelayedEgressAskOwner -> runner relay -> broker ─────


async def _start_tls_upstream(cert_path: Path, key_path: Path, host: str, received: list[bytes]):
    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await reader.readline())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    ctx = HostCertCache(cert_path, key_path).get_ssl_context(host)
    server = await asyncio.start_server(_handle, "127.0.0.1", 0, ssl=ctx)
    return server, server.sockets[0].getsockname()[1]


async def _send_https_via_proxy(
    proxy_port: int,
    upstream_port: int,
    bundle: Path,
    *,
    host: str = _HOST,
    method: str = "GET",
    path: str = "/v1/data",
) -> bytes:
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
        timeout=15,
    )


@pytest.mark.asyncio
async def test_end_to_end_proxy_relay_broker_allow_lease_deny_and_timeout(
    ca_paths,  # noqa: F811
    monkeypatch,
) -> None:
    cert_path, key_path, bundle = ca_paths
    received: list[bytes] = []
    upstream, upstream_port = await _start_tls_upstream(cert_path, key_path, _HOST, received)

    # In-memory approval broker HTTP stub supporting 202->wait->approve, 200 lease hit,
    # 202->wait->deny, and 202->wait->pending (hold timeout).
    broker_mode = {"mode": "approve_and_lease"}
    leases: set[tuple[str, str]] = set()
    broker_posts: list[dict[str, Any]] = []

    def _broker_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/approvals/egress-requests":
            body = json.loads(request.content)
            broker_posts.append(body)
            key = (body["method"], body["host"])
            if key in leases:
                return httpx.Response(200, json={"approved": True})
            return httpx.Response(202, json={"request_id": "apr_1", "status": "pending"})
        if request.url.path == "/v1/approvals/requests/apr_1/wait":
            mode = broker_mode["mode"]
            if mode == "approve_and_lease":
                leases.add((broker_posts[-1]["method"], broker_posts[-1]["host"]))
                return httpx.Response(200, json={"status": "approved", "approved": True})
            if mode == "deny":
                return httpx.Response(
                    200, json={"status": "denied", "approved": False, "reason": "Denied by owner"}
                )
            return httpx.Response(200, json={"status": "pending"})
        return httpx.Response(404)

    def _broker_client_factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(_broker_handler), base_url="http://broker.test"
        )

    set_egress_ask_owner_provider(
        lambda sid: BrokerEgressAskOwner(
            client_factory=_broker_client_factory,
            session_id=sid or "",
            hold_seconds=0.15,
        )
    )

    # Wire HarnessApp (ExecutorAdapter) + in-flight TurnContext + runner SSE relay pump.
    adapter = ExecutorAdapter(executor_factory=_StubExecutor)
    ctx = _make_turn_ctx()
    adapter._loop = asyncio.get_running_loop()
    adapter._current_ctx = ctx
    adapter._in_flight["resp_egress_001"] = ctx
    harness_app = adapter.build()
    harness_app.state.conversation_id = "conv_e2e"

    harness_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=harness_app), base_url="http://harness"
    )

    relay_tasks: set[asyncio.Task[None]] = set()

    async def _runner_pump() -> None:
        while True:
            event = await ctx._event_queue.get()
            if event is None:
                return
            if isinstance(event, EgressAskOwnerRequestEvent):
                task = asyncio.create_task(
                    relay_egress_ask_owner(
                        harness_client=harness_client,
                        conversation_id="conv_e2e",
                        request_id=event.request_id,
                        method=event.method,
                        host=event.host,
                        path=event.path,
                    )
                )
                relay_tasks.add(task)
                task.add_done_callback(relay_tasks.discard)

    pump_task = asyncio.create_task(_runner_pump())

    monkeypatch.setattr(asyncio.get_event_loop(), "getaddrinfo", _resolve_to_loopback())
    proxy = EgressProxy(
        parse_rules(["GET allowed.example.com/*"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle,
        block_private_destinations=False,
        ask_owner=adapter.egress_ask_owner_bridge(),
    )
    proxy_port = await proxy.start_tcp()

    try:
        # 1. First request raises a card -> owner approves -> 200 OK.
        resp1 = await _send_https_via_proxy(
            proxy_port, upstream_port, bundle, method="GET", path="/first"
        )
        assert b"200 OK" in resp1 and resp1.endswith(b"ok")
        assert broker_posts[-1]["session_id"] == "conv_e2e"

        # 2. Second request with same method/host hits the lease (HTTP 200 immediate) -> 200 OK.
        broker_mode["mode"] = "deny"  # would deny if it had to wait!
        resp2 = await _send_https_via_proxy(
            proxy_port, upstream_port, bundle, method="GET", path="/second"
        )
        assert b"200 OK" in resp2 and resp2.endswith(b"ok")

        # 3. Different method (POST) is not covered by GET lease -> owner denies -> 403.
        resp3 = await _send_https_via_proxy(
            proxy_port, upstream_port, bundle, method="POST", path="/blocked"
        )
        assert b"403 Forbidden" in resp3
        assert b"Denied by owner" in resp3

        # 4. Hold timeout -> fails closed with 403.
        broker_mode["mode"] = "timeout"
        resp4 = await _send_https_via_proxy(
            proxy_port, upstream_port, bundle, method="DELETE", path="/slow"
        )
        assert b"403 Forbidden" in resp4
        assert HOLD_TIMEOUT_REASON.encode() in resp4
    finally:
        await proxy.stop()
        ctx._event_queue.put_nowait(None)
        await pump_task
        await harness_client.aclose()
        upstream.close()
        await upstream.wait_closed()


# ── Claude SDK worker (_ClaudeRelay + prepare_claude_cli_path + harness) ──────


@pytest.mark.asyncio
async def test_claude_relay_asks_for_unlisted_host_but_never_for_model_host(
    ca_paths,  # noqa: F811
    monkeypatch,
) -> None:
    cert_path, key_path, bundle = ca_paths
    received: list[bytes] = []
    upstream, upstream_port = await _start_tls_upstream(cert_path, key_path, _HOST, received)
    monkeypatch.setattr(asyncio.get_event_loop(), "getaddrinfo", _resolve_to_loopback())

    asked: list[tuple[str, str, str]] = []

    class _RecordingAsker:
        async def ask(self, method: str, host: str, path: str) -> AskDecision:
            asked.append((method, host, path))
            return AskDecision(True)

    access = ClaudeModelAccess(
        base_url=f"https://{_MODEL_HOST}",
        auth_header="x-api-key",
        credential=lambda: "sk-ant-real",
    )
    relay = access.create_proxy(
        parse_rules(["GET static.example.com/*"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle,
        block_private_destinations=False,
        ask_owner=_RecordingAsker(),
    )
    proxy_port = await relay.start_tcp()
    try:
        # Unlisted third-party host asks owner and succeeds when approved.
        resp = await _send_https_via_proxy(
            proxy_port, upstream_port, bundle, host=_HOST, method="GET", path="/api"
        )
        assert b"200 OK" in resp
        assert asked == [("GET", _HOST, "/api")]

        # Model host stays a hard denial and NEVER asks the owner.
        assert relay._may_ask_owner_about(_MODEL_HOST) is False
        denial = await relay._ask_owner_or_denial("GET", _MODEL_HOST, "/admin")
        assert denial is not None and "denied by policy" in denial
        assert asked == [("GET", _HOST, "/api")]
    finally:
        await relay.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.asyncio
async def test_claude_sdk_harness_wires_egress_ask_owner_only_when_flag_enabled(
    monkeypatch,
) -> None:
    captured: list[Any] = []

    def _fake_build(*, egress_ask_owner: Any = None) -> Executor:
        captured.append(egress_ask_owner)
        return _StubExecutor()

    monkeypatch.setattr(claude_sdk_harness, "_build_claude_sdk_executor", _fake_build)

    # Flag off: _build_claude_sdk_executor called with no ask_owner (None).
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)
    with patch.object(ExecutorAdapter, "build", lambda self: self):
        adapter_off: Any = claude_sdk_harness.create_app()
    await adapter_off._ensure_executor_for_turn()
    assert captured == [None]

    # Flag on: _build_claude_sdk_executor receives RelayedEgressAskOwner bound to adapter.
    monkeypatch.setenv(FEATURES_ENV_VAR, "approval_broker,egress_ask_owner")
    with patch.object(ExecutorAdapter, "build", lambda self: self):
        adapter_on: Any = claude_sdk_harness.create_app()
    await adapter_on._ensure_executor_for_turn()
    assert isinstance(captured[-1], RelayedEgressAskOwner)
    assert captured[-1]._adapter is adapter_on


@pytest.mark.asyncio
async def test_codex_harness_wires_egress_ask_owner_only_when_flag_enabled(monkeypatch) -> None:
    captured: list[Any] = []

    def _fake_build(*, egress_ask_owner: Any = None) -> Executor:
        captured.append(egress_ask_owner)
        return _StubExecutor()

    monkeypatch.setattr(codex_harness, "_build_codex_executor", _fake_build)

    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)
    with patch.object(ExecutorAdapter, "build", lambda self: self):
        adapter_off: Any = codex_harness.create_app()
    await adapter_off._ensure_executor_for_turn()
    assert captured == [None]

    monkeypatch.setenv(FEATURES_ENV_VAR, "approval_broker,egress_ask_owner")
    with patch.object(ExecutorAdapter, "build", lambda self: self):
        adapter_on: Any = codex_harness.create_app()
    await adapter_on._ensure_executor_for_turn()
    assert isinstance(captured[-1], RelayedEgressAskOwner)
    assert captured[-1]._adapter is adapter_on


def test_prepare_codex_worker_forwards_egress_ask_owner(tmp_path: Path) -> None:
    """prepare_codex_worker forwards egress_ask_owner to start_egress_proxy."""
    fake_codex = tmp_path / "codex"
    fake_codex.write_text("#!/bin/sh\nexit 0\n")
    fake_codex.chmod(0o755)
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    spec = OSEnvSpec(
        sandbox=OSEnvSandboxSpec(type="linux_bwrap", egress_rules=["GET allowed.example.com/*"])
    )

    class _DummyAsker:
        async def ask(self, method: str, host: str, path: str) -> AskDecision:
            return AskDecision(True)

    asker = _DummyAsker()
    captured_ask_owners: list[Any] = []

    class _FakeHandle:
        relay_port = 41234
        socket_path = tmp_path / ".egress.sock"
        ca_bundle_path = tmp_path / "ca.pem"
        auth_token = None

        def stop(self) -> None:
            pass

    def _fake_start_egress_proxy(**kwargs: Any) -> Any:
        captured_ask_owners.append(kwargs.get("ask_owner"))
        return _FakeHandle()

    class _FakeBackend:
        def wrap_launcher_argv(self, argv, policy, cwd, target=None):
            return ["bwrap", *argv]

    with (
        patch("omnigent.inner.codex_worker.validate_harness_sandbox"),
        patch("omnigent.inner.codex_worker.get_backend", return_value=_FakeBackend()),
        patch(
            "omnigent.inner.codex_worker.create_exec_launcher",
            return_value=str(tmp_path / "launcher"),
        ),
        patch(
            "omnigent.inner.codex_worker.start_egress_proxy", side_effect=_fake_start_egress_proxy
        ),
    ):
        launch_with = prepare_codex_worker(
            codex_path=str(fake_codex),
            cwd=tmp_path,
            codex_home=codex_home,
            os_env=spec,
            spawn_env_names=["PATH"],
            worker_env={"PATH": "/usr/bin"},
            egress_ask_owner=asker,
        )
        launch_with.close()

        launch_without = prepare_codex_worker(
            codex_path=str(fake_codex),
            cwd=tmp_path,
            codex_home=codex_home,
            os_env=spec,
            spawn_env_names=["PATH"],
            worker_env={"PATH": "/usr/bin"},
        )
        launch_without.close()

    assert captured_ask_owners == [asker, None]


def test_prepare_claude_cli_path_forwards_egress_ask_owner_only_with_egress_rules(
    tmp_path: Path,
) -> None:
    """prepare_claude_cli_path forwards egress_ask_owner when egress_rules are configured."""
    fake_cli = tmp_path / "claude"
    fake_cli.write_text("#!/bin/sh\nexit 0\n")
    fake_cli.chmod(0o755)
    spec_with_rules = OSEnvSpec(
        sandbox=OSEnvSandboxSpec(type="linux_bwrap", egress_rules=["GET allowed.example.com/*"])
    )
    spec_offline = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))

    class _DummyAsker:
        async def ask(self, method: str, host: str, path: str) -> AskDecision:
            return AskDecision(True)

    asker = _DummyAsker()
    captured_ask_owners: list[Any] = []

    class _FakeHandle:
        relay_port = 41235
        socket_path = tmp_path / ".egress.sock"
        ca_bundle_path = tmp_path / "ca.pem"
        auth_token = "tok"

        def stop(self) -> None:
            pass

    def _fake_start_egress_proxy(**kwargs: Any) -> Any:
        captured_ask_owners.append(kwargs.get("ask_owner"))
        return _FakeHandle()

    fake_model_access = ClaudeModelAccess(
        base_url=f"https://{_MODEL_HOST}",
        auth_header="x-api-key",
        credential=lambda: "sk-ant-real",
    )

    with (
        patch("omnigent.inner.claude_sdk_executor.validate_harness_sandbox"),
        patch(
            "omnigent.inner.claude_sdk_executor.create_exec_launcher",
            return_value=str(tmp_path / "launcher"),
        ),
        patch(
            "omnigent.inner.claude_sdk_executor.start_egress_proxy",
            side_effect=_fake_start_egress_proxy,
        ),
    ):
        prep1 = prepare_claude_cli_path(
            str(fake_cli),
            spec_with_rules,
            cwd=str(tmp_path),
            worker_env={"PATH": "/usr/bin"},
            model_access=fake_model_access,
            egress_ask_owner=asker,
        )
        prep1.close()

        # Without egress_rules (offline model-only sandbox), ask_owner is NOT passed.
        prep2 = prepare_claude_cli_path(
            str(fake_cli),
            spec_offline,
            cwd=str(tmp_path),
            worker_env={"PATH": "/usr/bin"},
            model_access=fake_model_access,
            egress_ask_owner=asker,
        )
        prep2.close()

    assert captured_ask_owners == [asker, None]


def test_start_egress_proxy_uses_explicit_ask_owner(tmp_path: Path) -> None:
    """start_egress_proxy accepts an explicit ask_owner even when session_id is None."""

    class _DummyAsker:
        async def ask(self, method: str, host: str, path: str) -> AskDecision:
            return AskDecision(True)

    asker = _DummyAsker()
    handle = start_egress_proxy(
        rules=["GET allowed.example.com/*"],
        tmpdir=tmp_path,
        allow_private_destinations=False,
        require_auth=False,
        ask_owner=asker,
    )
    try:
        assert handle._proxy._ask_owner is asker
    finally:
        handle.stop()
