"""Cross-harness mid-turn burn-rate circuit breaker cutoff and escalation tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from omnigent.inner.executor import UsageDelta
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.server.burn_rate_config import burn_rate_setting
from omnigent.server.circuit_breaker import (
    FENCE_LABEL_KEY,
    CircuitBreaker,
    set_circuit_breaker,
)
from omnigent.server.routes._sessions.orchestration import (
    _accumulate_session_usage,
    _persist_native_cumulative_usage,
)
from omnigent.server.schemas import UsageDeltaEvent
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


class _FakeClock:
    def __init__(self, now: float = 3_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _RecordingActions:
    def __init__(self) -> None:
        self.interrupted: list[str] = []
        self.stopped: list[str] = []

    async def interrupt(self, session_id: str) -> bool:
        self.interrupted.append(session_id)
        return True

    async def hard_stop(self, session_id: str) -> bool:
        self.stopped.append(session_id)
        return True


def _translate_mid_turn_delta(usage: dict[str, Any]) -> dict[str, Any]:
    """Run ``UsageDelta`` through ``ExecutorAdapter._translate_event`` into its SSE dict."""
    emitted: list[Any] = []

    class _FakeCtx:
        def emit(self, event: Any) -> None:
            emitted.append(event)

    adapter = ExecutorAdapter(executor_factory=lambda: None)  # type: ignore[arg-type,return-value]
    adapter._translate_event(UsageDelta(usage=usage), _FakeCtx())  # type: ignore[arg-type]
    assert len(emitted) == 1
    assert isinstance(emitted[0], UsageDeltaEvent)
    return emitted[0].model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "harness",
    [
        "claude-native",
        "codex-native",
        "antigravity-native",
        "claude-sdk",
        "acp:claude-cloud",
    ],
)
async def test_mid_turn_cutoff_across_harnesses(tmp_path: Path, harness: str) -> None:
    """Mid-turn usage growth trips the circuit breaker, delivers tier-1 interrupt,
    and escalates to tier-2 stop_session when burn continues across all 5 harnesses.
    """
    db_name = harness.replace(":", "_")
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / f'{db_name}.db'}")
    conv = store.create_conversation()
    clock = _FakeClock()
    actions = _RecordingActions()
    events: list[dict[str, Any]] = []
    sleeps: list[float] = []

    # Low USD trip threshold ($0.10 over 60s) so a single mid-turn burst trips cleanly.
    config = {
        "burn_rate_circuit_breaker": {
            "mode": "enforce",
            "window": "60s",
            "warn_ratio": 0.5,
            "settle_seconds": 5,
            "escalation_grace_seconds": 15,
            "session": {
                "usd": 0.10,
            },
        }
    }

    is_native = harness in ("claude-native", "codex-native", "antigravity-native")
    cumulative_usd = 0.0
    cumulative_in = 0
    cumulative_out = 0

    def emit_mid_turn_burn(
        delta_usd: float, delta_in: int = 10_000, delta_out: int = 2_000
    ) -> None:
        nonlocal cumulative_usd, cumulative_in, cumulative_out
        cumulative_usd = round(cumulative_usd + delta_usd, 6)
        cumulative_in += delta_in
        cumulative_out += delta_out
        if is_native:
            # Native harnesses stream cumulative usage mid-turn via external_session_usage.
            _persist_native_cumulative_usage(
                conv.id,
                {
                    "model": "claude-sonnet-4-6",
                    "cumulative_input_tokens": cumulative_in,
                    "cumulative_output_tokens": cumulative_out,
                    "cumulative_cost_usd": cumulative_usd,
                },
                store,
            )
        else:
            # claude-sdk and acp:claude-cloud stream incremental UsageDelta mid-turn ->
            # ExecutorAdapter emits response.usage.delta -> relay calls _accumulate_session_usage.
            sse_event = _translate_mid_turn_delta(
                {
                    "input_tokens": delta_in,
                    "output_tokens": delta_out,
                    "total_tokens": delta_in + delta_out,
                    "cost_usd": delta_usd,
                    "model": "claude-sonnet-4-6",
                }
            )
            assert sse_event["type"] == "response.usage.delta"
            _accumulate_session_usage(sse_event, conv.id, store)

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)
        if len(sleeps) == 2:
            # Burn continues after the settle window -> watchdog must escalate to hard_stop.
            emit_mid_turn_burn(0.05)
        await asyncio.sleep(0)

    breaker = CircuitBreaker(
        burn_rate_setting(config),
        conversation_store=store,
        actions=actions,
        publish=lambda sid, payload: events.append({"to": sid, **payload}),
        clock=clock,
        sleep=fake_sleep,
        min_eval_interval_seconds=0,
        harness_resolver=lambda _conv: harness,
        owner_resolver=lambda _conv: "alice",
    )
    set_circuit_breaker(breaker)
    try:
        # Mid-turn burst crosses the $0.10 trip threshold before turn completion.
        emit_mid_turn_burn(0.15)
        await breaker.drain(watchdogs=True)
    finally:
        set_circuit_breaker(None)

    # Tier-1 interrupt delivered and fence persisted on the session.
    assert actions.interrupted == [conv.id]
    fenced = store.get_conversation(conv.id)
    assert fenced is not None
    assert FENCE_LABEL_KEY in (fenced.labels or {})

    # Because burn continued after the settle window, tier-2 hard_stop fired.
    assert sleeps == [5.0, 10.0]
    assert actions.stopped == [conv.id]
    breaker_actions = [e["action"] for e in events if e.get("type") == "session.circuit_breaker"]
    assert "interrupt" in breaker_actions
    assert "escalate_stop" in breaker_actions


@pytest.mark.asyncio
async def test_antigravity_native_runner_interrupt_and_stop_forward_without_live_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``antigravity-native`` returns from ``run_turn`` right after prompt injection,
    so active generation has no in-process ``_active_turns`` slot. Server-pushed
    ``interrupt`` must still reach ``AntigravityNativeExecutor.interrupt_session``
    (``CancelCascadeSteps``), and ``stop_session`` must also close the
    ``antigravity:main`` terminal so a runaway cascade is terminated cleanly.
    """
    import httpx

    from omnigent.runner.app import create_runner_app
    from omnigent.runner.resource_registry import (
        SessionResourceRegistry,
        SessionResourceView,
        terminal_resource_id,
    )
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    forwarded_interrupts: list[str] = []
    closed_terminals: list[tuple[str, str]] = []

    class _FakeHarnessClient:
        async def post(self, path: str, *, json: dict[str, Any], timeout: float = 3.0) -> Any:
            del timeout
            if json.get("type") == "interrupt":
                forwarded_interrupts.append(path)
            return httpx.Response(204)

    class _FakeProcessManager:
        async def get_client(
            self, conv_id: str, mode: str = "any", **_kwargs: Any
        ) -> _FakeHarnessClient:
            del conv_id, mode, _kwargs
            return _FakeHarnessClient()

        def has_active_turn(self, conv_id: str) -> bool:
            del conv_id
            return False

    async def _stub_launch_antigravity(ctx: Any) -> SessionResourceView:
        return SessionResourceView(
            id=terminal_resource_id("antigravity", "main"),
            type="terminal",
            session_id=ctx.session_id,
            name="antigravity",
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._launch_antigravity",
        _stub_launch_antigravity,
    )
    monkeypatch.setattr(
        "omnigent.runner.native._launch_antigravity",
        _stub_launch_antigravity,
    )

    agy_spec = AgentSpec(
        spec_version="v1",
        name="agy-test",
        executor=ExecutorSpec(type="omnigent", config={"harness": "antigravity-native"}),
    )

    async def _resolve_spec(_agent_id: str, _session_id: str | None = None) -> AgentSpec:
        return agy_spec

    session_id = "0123456789abcdef0123456789abcdef"
    resource_registry = SessionResourceRegistry()

    async def fake_close_terminal(sid: str, terminal_id: str) -> bool:
        closed_terminals.append((sid, terminal_id))
        return True

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={})),
        base_url="http://omnigent.test",
    ) as server_client:
        app = create_runner_app(
            server_client=server_client,
            process_manager=_FakeProcessManager(),  # type: ignore[arg-type]
            spec_resolver=_resolve_spec,
            resource_registry=resource_registry,
            runner_workspace=tmp_path,
        )

        with patch.object(
            resource_registry,
            "close_terminal",
            new=AsyncMock(side_effect=fake_close_terminal),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://runner.test"
            ) as client:
                r_create = await client.post(
                    "/v1/sessions",
                    json={"session_id": session_id, "agent_id": "ag_agy"},
                )
                assert r_create.status_code in (200, 201), r_create.text

                r_int = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "interrupt"},
                )
                assert r_int.status_code == 204
                assert forwarded_interrupts == [f"/v1/sessions/{session_id}/events"]
                assert closed_terminals == []

                r_stop = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "stop_session"},
                )
                assert r_stop.status_code == 204
                assert forwarded_interrupts == [
                    f"/v1/sessions/{session_id}/events",
                    f"/v1/sessions/{session_id}/events",
                ]
                assert closed_terminals == [
                    (session_id, terminal_resource_id("antigravity", "main")),
                ]
