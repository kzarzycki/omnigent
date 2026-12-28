"""The burn-rate circuit breaker: trips, fences, cuts, escalation and audit mode."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from omnigent.policies.types import EvaluationContext
from omnigent.runtime import usage_metrics
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.runtime.policies.session_fence import session_fence_reason, set_session_fence_check
from omnigent.server.burn_rate_config import burn_rate_setting
from omnigent.server.circuit_breaker import (
    FENCE_LABEL_KEY,
    CircuitBreaker,
    Fence,
    get_circuit_breaker,
    install_circuit_breaker,
    set_circuit_breaker,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes._sessions import orchestration
from omnigent.server.scheduled.fire import _make_reuse_dispatch
from omnigent.spec.types import Phase, PolicyAction
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle

PROJECT = "0123456789abcdef0123456789abcd02"  # pragma: allowlist secret


class FakeClock:
    def __init__(self, now: float = 2_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeActions:
    """Records the warnings and cuts the breaker asks for."""

    def __init__(self, *, active_sessions: set[str] | None = None) -> None:
        self.warned: list[tuple[str, str]] = []
        self.interrupted: list[str] = []
        self.stopped: list[str] = []
        self.active_sessions = active_sessions

    async def warn(self, session_id: str, message: str) -> bool:
        if self.active_sessions is not None and session_id not in self.active_sessions:
            return False
        self.warned.append((session_id, message))
        return True

    async def interrupt(self, session_id: str) -> bool:
        self.interrupted.append(session_id)
        return True

    async def hard_stop(self, session_id: str) -> bool:
        self.stopped.append(session_id)
        return True


class Harness:
    """A breaker over a real SQLite store with a fake clock, actions and event sink."""

    def __init__(self, db_uri: str, mode: str = "enforce", **overrides: Any) -> None:
        self.store = SqlAlchemyConversationStore(db_uri)
        self.clock = FakeClock()
        self.actions = FakeActions()
        self.events: list[dict[str, Any]] = []
        self.owners: dict[str, str] = {}
        self.sleeps: list[float] = []
        self.on_sleep: Callable[[int], None] = lambda _index: None
        self.config = {"burn_rate_circuit_breaker": {"mode": mode, **overrides}}
        self.breaker = self.build()

    def build(self) -> CircuitBreaker:
        async def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            self.clock.advance(seconds)
            self.on_sleep(len(self.sleeps))
            await asyncio.sleep(0)

        return CircuitBreaker(
            burn_rate_setting(self.config),
            conversation_store=self.store,
            actions=self.actions,
            publish=lambda sid, payload: self.events.append({"to": sid, **payload}),
            clock=self.clock,
            sleep=sleep,
            min_eval_interval_seconds=0,
            harness_resolver=lambda _conv: "claude-native",
            owner_resolver=lambda conv: self.owners.get(conv.id, "alice"),
        )

    def session(self, parent: Any = None, owner: str = "alice", **kwargs: Any) -> Any:
        conv = self.store.create_conversation(
            parent_conversation_id=parent.id if parent else None, **kwargs
        )
        self.owners[conv.id] = owner
        return self.store.get_conversation(conv.id)

    def burn(self, conv: Any, usd: float, tokens: int = 0) -> None:
        self.breaker.observe_usage(
            conv,
            usd=usd,
            input_tokens=tokens,
            output_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            model="m",
        )

    def actions_of(self, name: str) -> list[dict[str, Any]]:
        return [event for event in self.events if event["action"] == name]


@pytest.fixture
def harness(db_uri: str) -> Iterator[Harness]:
    yield Harness(db_uri)
    set_circuit_breaker(None)
    set_session_fence_check(None)


# The limits the breaker shipped with before they were calibrated upward. Tests of the
# tripping mechanics use these small limits so a few thousand tokens or a handful of dollars trip.
SMALL_LIMITS: dict[str, Any] = {
    "session": {"usd": 5, "weighted_tokens": 250_000, "raw_tokens": 2_000_000},
    "user": {"usd": 12, "weighted_tokens": 600_000, "raw_tokens": 5_000_000},
}


@pytest.fixture
def small_harness(db_uri: str) -> Iterator[Harness]:
    yield Harness(db_uri, **SMALL_LIMITS)
    set_circuit_breaker(None)
    set_session_fence_check(None)


@pytest.mark.asyncio
async def test_spawn_tree_rollup_and_interrupt(harness: Harness) -> None:
    root = harness.session()
    child = harness.session(parent=root)

    # 3.0 + 0.6 USD stays below 70% of $5 in sum... until the child's spend rolls up.
    harness.burn(root, 2.0)
    harness.burn(child, 1.0)
    await harness.breaker.drain()
    assert harness.actions.interrupted == [] and harness.events == []

    # The warning tier (70% of the trip) reports without cutting anything.
    harness.burn(child, 0.6)
    await harness.breaker.drain()
    assert [event["action"] for event in harness.events] == ["warn"]
    assert harness.events[0]["signal"] == "usd" and harness.events[0]["to"] == root.id
    assert harness.actions.interrupted == [] and harness.breaker.fence_in_memory(root.id) is None

    # The runaway child pushes the whole spawn tree over $5: root and child are cut.
    harness.burn(child, 2.0)
    await harness.breaker.drain()
    assert sorted(harness.actions.interrupted) == sorted([root.id, child.id])
    [interrupt] = harness.actions_of("interrupt")
    assert interrupt["to"] == root.id and interrupt["scope"] == "session"
    assert interrupt["signal"] == "usd" and interrupt["mode"] == "enforce"
    assert interrupt["value"] == pytest.approx(5.6) and interrupt["threshold"] == 5.0
    assert sorted(interrupt["target_session_ids"]) == sorted([root.id, child.id])
    fence = harness.breaker.fence_in_memory(root.id)
    assert fence is not None and fence.signal == "usd"
    # The fence is stored on the root only, and a child sees it through its root.
    assert harness.store.get_conversation(root.id).labels[FENCE_LABEL_KEY]
    assert FENCE_LABEL_KEY not in harness.store.get_conversation(child.id).labels
    assert harness.breaker.fence_for(child) is not None

    # More samples while fenced neither re-trip nor interrupt again.
    harness.burn(child, 1.0)
    await harness.breaker.drain()
    assert len(harness.actions.interrupted) == 2


@pytest.mark.asyncio
async def test_each_signal_trips_and_a_retry_loop_trips_first(small_harness: Harness) -> None:
    by_tokens = small_harness.session()
    small_harness.burn(by_tokens, 0.0, tokens=260_000)
    by_retry = small_harness.session()
    for index in range(8):
        small_harness.breaker.observe_tool_call(
            by_retry.id, "read_file", {"path": "a"}, f"c{index}"
        )
    by_errors = small_harness.session()
    for index in range(10):
        small_harness.breaker.observe_tool_call(by_errors.id, "bash", {"cmd": index}, f"e{index}")
        small_harness.breaker.observe_tool_result(by_errors.id, f"e{index}", True)
    await small_harness.breaker.drain()

    signals = {event["to"]: event["signal"] for event in small_harness.actions_of("interrupt")}
    assert signals == {
        by_tokens.id: "weighted_tokens",
        by_retry.id: "retry_loop",
        by_errors.id: "retry_loop",
    }
    # The loop was cut long before any usage threshold was near.
    assert small_harness.breaker.backend.snapshot_session(by_retry.id, 600, 120).usd == 0  # type: ignore[union-attr]
    assert small_harness.actions.interrupted.count(by_retry.id) == 1


@pytest.mark.asyncio
async def test_raw_tokens_and_quota_velocity_trip(small_harness: Harness) -> None:
    by_raw = small_harness.session()
    small_harness.breaker.observe_usage(
        by_raw, usd=0, input_tokens=0, output_tokens=0, cache_read_tokens=2_100_000,
        cache_write_tokens=0, model="m",
    )  # fmt: skip
    quota_user = small_harness.session(owner="bob")
    small_harness.burn(quota_user, 0.5)
    for used in (10.0, 20.0, 30.0, 37.0):
        small_harness.breaker.observe_rate_limits(
            quota_user, {"limit_id": "codex", "primary": {"used_percent": used, "resets_at": 99}}
        )
        small_harness.clock.advance(30)
    await small_harness.breaker.drain()

    interrupts = {event["to"]: event for event in small_harness.actions_of("interrupt")}
    assert interrupts[by_raw.id]["signal"] == "raw_tokens"
    assert interrupts[quota_user.id]["scope"] == "user"
    assert interrupts[quota_user.id]["signal"] == "quota_velocity"
    # 15% is the user-scope warning level, reported on the way up.
    assert any(
        event["action"] == "warn" and event["signal"] == "quota_velocity"
        for event in small_harness.events
    )


@pytest.mark.asyncio
async def test_user_fleet_targets_top_burner(small_harness: Harness) -> None:
    top = small_harness.session()
    middle = small_harness.session()
    small = small_harness.session()
    top_child = small_harness.session(parent=top)
    idle = small_harness.session()
    other_user = small_harness.session(owner="bob")

    small_harness.burn(idle, 4.0)  # burned long ago: idle by the time the fleet trips
    small_harness.clock.advance(620)
    small_harness.burn(other_user, 4.9)
    small_harness.burn(top, 2.0)
    small_harness.burn(top_child, 2.9)  # the top root's tree totals 4.9
    small_harness.burn(middle, 4.5)
    small_harness.burn(small, 2.5)
    await small_harness.breaker.drain()
    assert small_harness.actions.interrupted == []  # 9.9 + ... still below $12

    small_harness.burn(small, 0.9)  # alice's fleet reaches 12.8 USD in the window
    await small_harness.breaker.drain()

    # Only the highest burner is cut: removing it brings the fleet under the warn level.
    assert sorted(small_harness.actions.interrupted) == sorted([top.id, top_child.id])
    [interrupt] = small_harness.actions_of("interrupt")
    assert interrupt["scope"] == "user" and interrupt["to"] == top.id
    assert small_harness.breaker.fence_in_memory(top.id) is not None
    for untouched in (middle, small, idle, other_user):
        assert small_harness.breaker.fence_in_memory(untouched.id) is None
        assert FENCE_LABEL_KEY not in small_harness.store.get_conversation(untouched.id).labels

    # The fleet is still over its warn level only if more than one root had to go.
    small_harness.burn(middle, 6.0)
    await small_harness.breaker.drain()
    assert (
        small_harness.breaker.fence_in_memory(middle.id) is None
        or middle.id in small_harness.actions.interrupted
    )


@pytest.mark.asyncio
async def test_fence_blocks_followups_and_persists(
    harness: Harness, client: httpx.AsyncClient, app: Any
) -> None:
    root = harness.session()
    child = harness.session(parent=root)
    harness.burn(child, 6.0)
    await harness.breaker.drain()
    fence = harness.breaker.fence_for(child)
    assert fence is not None and fence.root_conversation_id == root.id
    assert "circuit breaker" in harness.breaker.deny_reason(fence)

    # request and tool_call policy phases are denied on the whole tree; others pass.
    set_session_fence_check(
        lambda root_id: (
            harness.breaker.deny_reason(f)
            if (f := harness.breaker.fence_for_root(root_id))
            else None
        )
    )
    engine = PolicyEngine(
        policies=[],
        label_defs={},
        ask_timeout=30,
        conversation_id=child.id,
        initial_labels={},
        conversation_store=harness.store,
        root_conversation_id=root.id,
    )
    for phase in (Phase.REQUEST, Phase.TOOL_CALL):
        result = await engine.evaluate(EvaluationContext(phase=phase, content={"name": "bash"}))
        assert result.action is PolicyAction.DENY
        assert result.deciding_policy == "burn_rate_circuit_breaker"
        assert "fenced this session" in (result.reason or "")
    allowed = await engine.evaluate(EvaluationContext(phase=Phase.RESPONSE, content="done"))
    assert allowed.action is PolicyAction.ALLOW

    # A scheduled prompt is refused before the runner is even woken.
    set_circuit_breaker(harness.breaker)
    dispatch = _make_reuse_dispatch(SimpleNamespace())
    with pytest.raises(RuntimeError, match="circuit breaker fenced"):
        await dispatch(child, SimpleNamespace(kind="session", execution_target="connected_host"))  # type: ignore[arg-type]

    # The fence survives a server restart: a new process reads it from the root's label.
    restarted = harness.build()
    assert restarted.fence_in_memory(root.id) is None
    revived = restarted.fence_for(harness.store.get_conversation(child.id))
    assert revived is not None and revived.signal == "usd"
    assert revived.reason == fence.reason

    # Resuming lifts it everywhere and snoozes new trips.
    assert await harness.breaker.resume(root.id, snooze_seconds=300) is True
    assert harness.breaker.fence_for(child) is None
    assert FENCE_LABEL_KEY not in harness.store.get_conversation(root.id).labels
    assert session_fence_reason(root.id) is None
    [resumed] = harness.actions_of("resume")
    assert resumed["to"] == root.id
    harness.burn(child, 9.0)
    await harness.breaker.drain()
    assert len(harness.actions_of("interrupt")) == 1  # snoozed: no second cut

    # A fence also expires on its own.
    expiring = harness.session()
    harness.store.set_labels(
        expiring.id,
        {
            FENCE_LABEL_KEY: Fence(
                expiring.id, "session", "usd", 0.0, harness.clock.now - 1, 9.0, 5.0, 600.0
            ).to_label()
        },
    )
    assert restarted.fence_for(harness.store.get_conversation(expiring.id)) is None


@pytest.mark.asyncio
async def test_fenced_session_refuses_new_messages(
    harness: Harness, client: httpx.AsyncClient, app: Any
) -> None:
    created = await post_session_bundle(
        client.post, "/v1/sessions", build_agent_bundle(name="hello_world")
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    store = app.state.conversation_store
    breaker = CircuitBreaker(
        burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "enforce"}}),
        conversation_store=store,
        actions=FakeActions(),
        harness_resolver=lambda _conv: "claude-native",
    )
    store.set_labels(
        session_id,
        {
            FENCE_LABEL_KEY: Fence(
                session_id, "session", "usd", 1.0, 9e12, 9.0, 5.0, 600.0
            ).to_label()
        },
    )
    set_circuit_breaker(breaker)
    try:
        for event_type in ("message", "session_message"):
            body = {"type": event_type, "data": {"role": "user", "content": "hello"}}
            response = await client.post(f"/v1/sessions/{session_id}/events", json=body)
            assert response.status_code == 409, (event_type, response.text)
            assert "circuit breaker" in response.text
        # Interrupts and other controls still pass.
        interrupt = await client.post(
            f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
        )
        assert interrupt.status_code != 409
        # Clients cannot forge or clear the fence label.
        forged = await client.patch(
            f"/v1/sessions/{session_id}", json={"labels": {FENCE_LABEL_KEY: "{}"}}
        )
        assert forged.status_code == 400
    finally:
        set_circuit_breaker(None)


@pytest.mark.asyncio
async def test_escalation_watchdog_to_hard_stop(db_uri: str) -> None:
    # Burn that keeps climbing after the settle window is hard-stopped.
    climbing = Harness(db_uri)
    root = climbing.session()
    child = climbing.session(parent=root)

    def burn_during_grace(index: int) -> None:
        if index == 1:  # flush still in flight inside the settle window: ignored
            climbing.burn(child, 0.4)
        if index == 2:  # still climbing after the settle window: escalate
            climbing.burn(child, 0.2)

    climbing.on_sleep = burn_during_grace
    climbing.burn(child, 6.0)
    await climbing.breaker.drain(watchdogs=True)
    assert sorted(climbing.actions.interrupted) == sorted([root.id, child.id])
    assert climbing.sleeps == [5.0, 25.0]
    assert sorted(climbing.actions.stopped) == sorted([root.id, child.id])
    [escalated] = climbing.actions_of("escalate_stop")
    assert escalated["to"] == root.id and escalated["mode"] == "enforce"

    # Burn that stops after the interrupt (even with a late flush) is left alone.
    settled = Harness(db_uri)
    quiet = settled.session()
    settled.on_sleep = lambda index: settled.burn(quiet, 0.3) if index == 1 else None
    settled.burn(quiet, 6.0)
    await settled.breaker.drain(watchdogs=True)
    assert settled.sleeps == [5.0, 25.0]
    assert settled.actions.interrupted == [quiet.id]
    assert settled.actions.stopped == []
    assert settled.actions_of("escalate_stop") == []

    # Resuming during the grace window cancels the escalation.
    resumed = Harness(db_uri)
    paused = resumed.session()

    def resume_then_burn(index: int) -> None:
        if index == 1:
            resumed.breaker._fences.pop(paused.id)  # as resume() does, minus the database
        if index == 2:
            resumed.burn(paused, 1.0)

    resumed.on_sleep = resume_then_burn
    resumed.burn(paused, 6.0)
    await resumed.breaker.drain(watchdogs=True)
    assert resumed.actions.stopped == []


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(
        usage_metrics.otel_metrics, "get_meter", MeterProvider(metric_readers=[reader]).get_meter
    )
    usage_metrics._burn_rate_instruments.cache_clear()
    yield reader
    usage_metrics._burn_rate_instruments.cache_clear()


def _points(reader: InMemoryMetricReader) -> dict[str, list[tuple[dict[str, Any], float]]]:
    data = reader.get_metrics_data()
    assert data is not None
    return {
        metric.name: [(dict(p.attributes or {}), p.value) for p in metric.data.data_points]
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


@pytest.mark.asyncio
async def test_audit_mode_and_exclusions(db_uri: str, metrics: InMemoryMetricReader) -> None:
    audit = Harness(
        db_uri,
        mode="audit",
        exclude={"users": ["ci-bot"], "projects": [PROJECT], "labels": ["omni.role=verifier"]},
    )
    runaway = audit.session()
    by_user = audit.session(owner="ci-bot")
    by_project = audit.session(project_id=PROJECT)
    by_label = audit.session(labels={"omni.role": "verifier"})
    labelled_root = audit.session(labels={"omni.role": "verifier"})
    child_of_excluded = audit.session(parent=labelled_root)

    for conv in (runaway, by_user, by_project, by_label, child_of_excluded):
        audit.burn(conv, 7.0)
    await audit.breaker.drain()

    # Audit mode evaluates and counts the trip but never cuts anything.
    assert audit.actions.interrupted == [] and audit.actions.stopped == []
    assert audit.breaker.fence_in_memory(runaway.id) is None
    assert FENCE_LABEL_KEY not in audit.store.get_conversation(runaway.id).labels
    assert audit.actions_of("interrupt") == []
    points = _points(metrics)
    events = {
        (labels["action"], labels["signal"], labels["scope"], labels["mode"]): value
        for labels, value in points[usage_metrics.CIRCUIT_BREAKER_EVENTS_METRIC_NAME]
    }
    assert events[("audit_trip", "usd", "session", "audit")] == 1  # the runaway only
    assert not any(action == "interrupt" for action, *_ in events)
    # Excluded users, projects and labels (also through the root) record nothing.
    for skipped in (by_user, by_project, by_label, child_of_excluded):
        assert audit.breaker.backend.snapshot_session(skipped.id, 600, 120) is None
    # The burn-rate gauges are exported for what is monitored.
    assert points[usage_metrics.BURN_RATE_COST_METRIC_NAME]
    token_modes = {
        labels["token_mode"] for labels, _ in points[usage_metrics.BURN_RATE_TOKENS_METRIC_NAME]
    }
    assert token_modes == {"weighted", "raw"}

    # The same runaway in enforce mode counts an interrupt with mode="enforce".
    enforce = Harness(db_uri)
    enforce.burn(enforce.session(), 7.0)
    await enforce.breaker.drain()
    counted = {
        (labels["action"], labels["mode"])
        for labels, _ in _points(metrics)[usage_metrics.CIRCUIT_BREAKER_EVENTS_METRIC_NAME]
    }
    assert ("interrupt", "enforce") in counted and ("audit_trip", "audit") in counted


def test_breaker_is_opt_in_by_feature_and_mode(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    on = FeatureFlags(frozenset({Feature.BURN_RATE_CIRCUIT_BREAKER}))
    off = FeatureFlags()
    config = {"burn_rate_circuit_breaker": {"mode": "enforce"}}
    wiring = {"conversation_store": store, "runner_router": None, "host_registry": None}
    try:
        # Both the feature and a non-off mode are required: either alone leaves it off.
        assert install_circuit_breaker(config, off, **wiring) is None
        assert install_circuit_breaker({}, on, **wiring) is None
        assert get_circuit_breaker() is None and session_fence_reason("root") is None

        breaker = install_circuit_breaker(config, on, **wiring)
        assert breaker is not None and get_circuit_breaker() is breaker
        # Rebuilding the app with the breaker disabled uninstalls it.
        assert install_circuit_breaker(config, off, **wiring) is None
        assert get_circuit_breaker() is None
    finally:
        set_circuit_breaker(None)
        set_session_fence_check(None)


@pytest.mark.asyncio
async def test_usage_chokepoints_feed_the_breaker(harness: Harness) -> None:
    root = harness.session()
    set_circuit_breaker(harness.breaker)
    # Relay path: per-turn deltas from a terminal response.
    orchestration._accumulate_session_usage(
        {
            "usage": {
                "input_tokens": 100,
                "output_tokens": 50,
                "total_tokens": 150,
                "cost_usd": 1.25,
                "model": "m",
            }
        },
        root.id,
        harness.store,
    )
    snap = harness.breaker.backend.snapshot_session(root.id, 600, 120)
    assert snap is not None and snap.usd == pytest.approx(1.25) and snap.raw_tokens == 150

    # Native path: cumulative totals, and the larger of display and policy cost counts once.
    native = harness.session()
    orchestration._persist_native_cumulative_usage(
        native.id, {"cumulative_cost_usd": 0.5, "policy_cost_usd": 2.0}, harness.store
    )
    snap = harness.breaker.backend.snapshot_session(native.id, 600, 120)
    assert snap is not None and snap.usd == pytest.approx(2.0)
    orchestration._persist_native_cumulative_usage(
        native.id, {"cumulative_cost_usd": 2.0, "policy_cost_usd": 2.0}, harness.store
    )
    snap = harness.breaker.backend.snapshot_session(native.id, 600, 120)
    # Display caught up to the policy figure: the high-water mark is unchanged, so nothing new.
    assert snap is not None and snap.usd == pytest.approx(2.0)

    # Real spend of 3.00 is recorded as 3.00, never 3.00 + 2.50 (in-flight, then settled).
    settled = harness.session()
    orchestration._persist_native_cumulative_usage(
        settled.id, {"cumulative_cost_usd": 0.5, "policy_cost_usd": 3.0}, harness.store
    )
    orchestration._persist_native_cumulative_usage(
        settled.id, {"cumulative_cost_usd": 3.0, "policy_cost_usd": 3.0}, harness.store
    )
    snap = harness.breaker.backend.snapshot_session(settled.id, 600, 120)
    assert snap is not None and snap.usd == pytest.approx(3.0)

    # Rate limits ride the native report too.
    orchestration._persist_native_cumulative_usage(
        native.id,
        {
            "cumulative_cost_usd": 2.0,
            "rate_limits": {
                "limit_id": "codex",
                "primary": {"used_percent": 30.0, "window_minutes": 300},
            },
        },
        harness.store,
    )
    user = harness.breaker.backend.snapshot_user("alice", 600)
    assert user is not None and {r.root_conversation_id for r in user.roots} == {
        root.id,
        native.id,
        settled.id,
    }

    # Tool calls from either path reach the retry-loop ring.
    await orchestration._observe_burn_rate_tool_call(
        root.id, "function_call", {"name": "bash", "arguments": '{"cmd": "ls"}', "call_id": "c1"}
    )
    await orchestration._observe_burn_rate_tool_call(
        root.id, "function_call_output", {"call_id": "c1", "output": "Error: boom"}
    )
    snap = harness.breaker.backend.snapshot_session(root.id, 600, 120)
    assert snap is not None and snap.retry.consecutive_errors == 1

    # With no breaker installed the hooks cost nothing and change nothing.
    set_circuit_breaker(None)
    orchestration._observe_burn_rate_usage({"total_cost_usd": 99.0}, model="m", conv=root)
    await orchestration._observe_burn_rate_tool_call(root.id, "function_call", {"name": "x"})


@pytest.mark.asyncio
async def test_user_fleet_cuts_by_the_tripped_signal_not_usd(small_harness: Harness) -> None:
    innocent = small_harness.session()
    runaways = [small_harness.session() for _ in range(3)]
    small_harness.breaker.observe_usage(
        innocent,
        usd=0.5,
        input_tokens=10_000,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
        model="m",
    )
    for runaway in runaways:  # unpriced: 0 USD, 1.8M raw tokens but only 180k weighted
        small_harness.breaker.observe_usage(
            runaway,
            usd=0.0,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=1_800_000,
            cache_write_tokens=0,
            model="m",
        )
    await small_harness.breaker.drain()

    [interrupt] = small_harness.actions_of("interrupt")[:1]
    assert interrupt["signal"] == "raw_tokens" and interrupt["scope"] == "user"
    assert innocent.id not in small_harness.actions.interrupted
    assert small_harness.actions.interrupted
    assert set(small_harness.actions.interrupted) <= {r.id for r in runaways}


@pytest.mark.asyncio
async def test_user_trip_from_a_snoozed_session_still_cuts_the_others(
    small_harness: Harness,
) -> None:
    snoozed = small_harness.session()
    first = small_harness.session()
    second = small_harness.session()
    small_harness.burn(first, 4.9)
    small_harness.burn(second, 4.9)
    await small_harness.breaker.resume(snoozed.id, snooze_seconds=300)

    small_harness.burn(snoozed, 4.0)  # the snoozed session's sample pushes the fleet to 13.8 USD
    await small_harness.breaker.drain()

    assert small_harness.actions.interrupted
    assert snoozed.id not in small_harness.actions.interrupted
    assert set(small_harness.actions.interrupted) <= {first.id, second.id}


def test_session_info_cache_is_safe_across_threads(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from omnigent.server import circuit_breaker as module

    monkeypatch.setattr(module, "_SESSION_INFO_CACHE_MAX", 4)
    convs = [harness.session() for _ in range(40)]
    errors: list[BaseException] = []

    def work(chunk: list[Any]) -> None:
        try:
            for _ in range(20):
                for conv in chunk:
                    harness.breaker.knows(conv.id)
                    harness.breaker._info(conv)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(convs[i::4],)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(harness.breaker._infos) <= 4


@pytest.mark.asyncio
async def test_warn_injects_model_warning_in_enforce_mode_only(db_uri: str) -> None:
    # Enforce mode injects an actionable warning into active sessions of the triggering root.
    enforce = Harness(db_uri, mode="enforce")
    root = enforce.session()
    child = enforce.session(parent=root)
    enforce.burn(root, 2.0)
    enforce.burn(child, 1.6)  # $3.60 >= 70% of $5.00
    await enforce.breaker.drain()

    assert sorted(sid for sid, _ in enforce.actions.warned) == sorted([root.id, child.id])
    msg = enforce.actions.warned[0][1]
    assert "[Burn-rate circuit breaker warning]" in msg
    assert "3.6 USD" in msg and "limit 5" in msg
    assert "interrupted and fenced" in msg
    assert "token efficiency" in msg
    assert "Change strategy now" not in msg
    [warn_event] = enforce.actions_of("warn")
    assert sorted(warn_event["target_session_ids"]) == sorted([root.id, child.id])
    assert enforce.actions.interrupted == []

    # Rate-limiting: another sample in the same window does not re-warn.
    enforce.burn(child, 0.2)
    await enforce.breaker.drain()
    assert len(enforce.actions.warned) == 2

    # Snooze prevents warnings on the snoozed root.
    snoozed = enforce.session()
    await enforce.breaker.resume(snoozed.id, snooze_seconds=300)
    enforce.burn(snoozed, 3.6)
    await enforce.breaker.drain()
    assert not any(sid == snoozed.id for sid, _ in enforce.actions.warned)

    # Idle sessions (warn returns False) are skipped and omitted from target_session_ids.
    idle_harness = Harness(db_uri, mode="enforce")
    idle_harness.actions.active_sessions = set()
    idle_root = idle_harness.session()
    idle_harness.burn(idle_root, 3.6)
    await idle_harness.breaker.drain()
    assert idle_harness.actions.warned == []
    [idle_warn] = idle_harness.actions_of("warn")
    assert "target_session_ids" not in idle_warn

    # Retry-loop warn targets the offending child session directly.
    retry_root = enforce.session()
    retry_child = enforce.session(parent=retry_root)
    for idx in range(6):  # ceil(8 * 0.7) == 6 triggers retry_loop warn
        enforce.breaker.observe_tool_call(retry_child.id, "read_file", {"path": "x"}, f"rc{idx}")
    await enforce.breaker.drain()
    retry_warns = [(sid, m) for sid, m in enforce.actions.warned if sid == retry_child.id]
    assert len(retry_warns) == 1
    assert "repeated or failing tool calls" in retry_warns[0][1]

    # User-scope warn (quota_velocity) warns active sessions of the triggering root.
    quota_root = enforce.session(owner="carol")
    for used in (10.0, 26.0):
        enforce.breaker.observe_rate_limits(
            quota_root, {"limit_id": "codex", "primary": {"used_percent": used, "resets_at": 99}}
        )
        enforce.clock.advance(30)
    await enforce.breaker.drain()
    quota_warns = [(sid, m) for sid, m in enforce.actions.warned if sid == quota_root.id]
    assert len(quota_warns) == 1
    assert "% of subscription quota" in quota_warns[0][1]

    # Audit mode stays completely non-invasive: no model warning injected.
    audit = Harness(db_uri, mode="audit")
    audit_root = audit.session()
    audit.burn(audit_root, 3.6)
    await audit.breaker.drain()
    assert audit.actions.warned == []
    [audit_warn] = audit.actions_of("warn")
    assert audit_warn["mode"] == "audit"
    assert "target_session_ids" not in audit_warn

    # Backwards compatibility: a legacy BreakerActions double without warn() still works cleanly.
    class _LegacyActions:
        async def interrupt(self, session_id: str) -> bool:
            return True

        async def hard_stop(self, session_id: str) -> bool:
            return True

    legacy_events: list[dict[str, Any]] = []
    legacy_store = SqlAlchemyConversationStore(db_uri)
    legacy_root = legacy_store.create_conversation()
    legacy_breaker = CircuitBreaker(
        burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "enforce"}}),
        conversation_store=legacy_store,
        actions=_LegacyActions(),  # type: ignore[arg-type]
        publish=lambda sid, payload: legacy_events.append({"to": sid, **payload}),
        min_eval_interval_seconds=0,
        harness_resolver=lambda _conv: "claude-native",
        owner_resolver=lambda _conv: "alice",
    )
    legacy_breaker.observe_usage(
        legacy_root,
        usd=3.6,
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
        model="m",
    )
    await legacy_breaker.drain()
    assert [e["action"] for e in legacy_events] == ["warn"]
    assert "target_session_ids" not in legacy_events[0]


@pytest.mark.asyncio
async def test_server_breaker_actions_warn_active_turn_only(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.circuit_breaker import ServerBreakerActions
    from omnigent.server.routes import sessions as sessions_facade

    store = SqlAlchemyConversationStore(db_uri)
    actions = ServerBreakerActions(
        conversation_store=store,
        runner_router=None,
        host_registry=None,
    )
    session_id = "0123456789abcdef0123456789abcde1"
    posted: list[tuple[str, dict[str, Any]]] = []
    next_status = 204
    raise_on_post = False

    class _FakeRunnerClient:
        async def post(self, path: str, *, json: dict[str, Any], timeout: float = 5.0) -> Any:
            del timeout
            if raise_on_post:
                raise httpx.ConnectError("runner gone")
            posted.append((path, json))
            return httpx.Response(next_status)

    runner_client: Any = _FakeRunnerClient()

    async def _fake_get_runner_client(*_args: Any, **_kwargs: Any) -> Any:
        return runner_client

    monkeypatch.setattr(sessions_facade, "_get_runner_client", _fake_get_runner_client)
    try:
        # Idle, waiting, or failed cached status short-circuits without contacting the runner.
        for status in ("idle", "waiting", "failed"):
            sessions_facade._session_status_cache[session_id] = status
            assert await actions.warn(session_id, "slow down") is False
            assert posted == []

        # Running status delivers steer_active_turn to the runner and returns True on 204.
        sessions_facade._session_status_cache[session_id] = "running"
        assert await actions.warn(session_id, "slow down") is True
        assert posted == [
            (
                f"/v1/sessions/{session_id}/events",
                {
                    "type": "steer_active_turn",
                    "content": [{"type": "input_text", "text": "slow down"}],
                },
            )
        ]

        # Runner refusal (409 no active turn, 422 older runner) degrades cleanly to False.
        for code in (409, 422):
            next_status = code
            assert await actions.warn(session_id, "slow down") is False

        # Transport error degrades cleanly to False.
        raise_on_post = True
        assert await actions.warn(session_id, "slow down") is False
        raise_on_post = False

        # No connected runner returns False without waking anything.
        runner_client = None
        assert await actions.warn(session_id, "slow down") is False
    finally:
        sessions_facade._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
async def test_interrupted_parallel_tool_calls_do_not_trip_breaker(
    small_harness: Harness,
) -> None:
    from omnigent.server.circuit_breaker import set_circuit_breaker
    from omnigent.server.routes._sessions.helpers import _publish_interrupted
    from omnigent.server.routes._sessions.orchestration import _observe_burn_rate_tool_call

    breaker = small_harness.breaker
    set_circuit_breaker(breaker)
    try:
        # 1) Sibling parallel cancellations after 1 real error must not warn or fence.
        s1 = small_harness.session()
        await _observe_burn_rate_tool_call(
            s1.id, "function_call", {"name": "bash", "arguments": "cmd-0", "call_id": "p0"}
        )
        await _observe_burn_rate_tool_call(
            s1.id,
            "function_call_output",
            {"call_id": "p0", "is_error": True, "output": "Error: command failed"},
        )
        for idx in range(1, 12):
            await _observe_burn_rate_tool_call(
                s1.id,
                "function_call",
                {"name": "bash", "arguments": f"cmd-{idx}", "call_id": f"p{idx}"},
            )
            await _observe_burn_rate_tool_call(
                s1.id,
                "function_call_output",
                {
                    "call_id": f"p{idx}",
                    "is_error": True,
                    "output": "<tool_use_error>Sibling tool call errored</tool_use_error>",
                },
            )
        await breaker.drain()
        assert breaker.fence_for_root(s1.id) is None
        assert small_harness.actions.interrupted == []

        # 2) In-flight parallel calls aborted by an interrupt (even with generic harness ERROR
        #    text) must not increment consecutive_errors or fence the session.
        s2 = small_harness.session()
        for idx in range(12):
            breaker.observe_tool_call(s2.id, "run_command", f"cmd-{idx}", f"i{idx}")
        _publish_interrupted(s2.id)
        for idx in range(12):
            breaker.observe_tool_result(s2.id, f"i{idx}", is_error=True)
        await breaker.drain()
        assert breaker.fence_for_root(s2.id) is None
        snap = breaker.backend.snapshot_session(s2.id, 600, 120)
        assert snap is not None and snap.retry.consecutive_errors == 0

        # 3) Real consecutive failures AFTER the interrupt still trip normally.
        for idx in range(10):
            breaker.observe_tool_call(s2.id, "run_command", f"after-{idx}", f"a{idx}")
            breaker.observe_tool_result(s2.id, f"a{idx}", is_error=True)
        await breaker.drain()
        assert breaker.fence_for_root(s2.id) is not None

        # 4) Parallel calls still in flight when the breaker itself cuts a session do not
        #    increment consecutive_errors when their abort errors land, and inbox alert
        #    tool calls render cancelled calls as "ok" (never "error" or "pending").
        s3 = small_harness.session()
        breaker.observe_tool_call(s3.id, "run_command", "in-flight-1", "cut-1")
        breaker.observe_tool_call(s3.id, "run_command", "in-flight-2", "cut-2")
        small_harness.burn(s3, 6.0)
        await breaker.drain()
        assert breaker.fence_for_root(s3.id) is not None
        breaker.observe_tool_result(s3.id, "cut-1", is_error=True)
        breaker.observe_tool_result(s3.id, "cut-2", is_error=True)
        snap_after = breaker.backend.snapshot_session(s3.id, 600, 120)
        assert snap_after is not None and snap_after.retry.consecutive_errors == 0
        assert all(rec.cancelled and rec.is_error is False for rec in snap_after.recent_tool_calls)

        # 5) Orchestration event path (`_observe_burn_rate_tool_call`) forwards `cancelled=True`:
        #    - identical arguments on cancelled siblings do not inflate `identical_calls`
        #    - cancelled siblings between real errors do not reset `consecutive_errors`
        #    - real ACP / agy-cloud cancellation text is ignored
        #    - antigravity-native terminal-ERROR marker emitted as a pair stays non-error
        acp_cancel_output = "[Cancelled — tool execution was interrupted.]"

        s4 = small_harness.session()
        same_args = '{"command": "sleep 10"}'
        # 2 real errors, then 9 cancelled siblings with identical arguments, then 2 real errors.
        for idx in range(2):
            await _observe_burn_rate_tool_call(
                s4.id,
                "function_call",
                {"name": "run_command", "arguments": f"err-{idx}", "call_id": f"e{idx}"},
            )
            await _observe_burn_rate_tool_call(
                s4.id,
                "function_call_output",
                {"call_id": f"e{idx}", "is_error": True, "output": "Error: failed"},
            )
        for idx in range(9):
            cancel_text = (
                acp_cancel_output
                if idx % 2 == 0
                else "<tool_use_error>Sibling tool call errored</tool_use_error>"
            )
            await _observe_burn_rate_tool_call(
                s4.id,
                "function_call",
                {"name": "run_command", "arguments": same_args, "call_id": f"c{idx}"},
            )
            await _observe_burn_rate_tool_call(
                s4.id,
                "function_call_output",
                {"call_id": f"c{idx}", "is_error": True, "output": cancel_text},
            )
        for idx in range(2, 4):
            await _observe_burn_rate_tool_call(
                s4.id,
                "function_call",
                {"name": "run_command", "arguments": f"err-{idx}", "call_id": f"e{idx}"},
            )
            await _observe_burn_rate_tool_call(
                s4.id,
                "function_call_output",
                {"call_id": f"e{idx}", "is_error": True, "output": "Error: failed again"},
            )
        snap4 = breaker.backend.snapshot_session(s4.id, 600, 120)
        assert snap4 is not None
        assert snap4.retry.identical_calls == 1
        assert snap4.retry.consecutive_errors == 4

        # Trigger a trip after a cancelled call and verify the inbox alert renders status "ok".
        recorded_alerts: list[Any] = []

        class _AlertRecorder:
            def notify(self, alert: Any) -> None:
                recorded_alerts.append(alert)

            def resolve(self, *_args: Any, **_kwargs: Any) -> None:
                return None

        breaker._notifier = _AlertRecorder()  # type: ignore[assignment]
        s6 = small_harness.session()
        await _observe_burn_rate_tool_call(
            s6.id, "function_call", {"name": "run_command", "arguments": "k", "call_id": "alert-c"}
        )
        await _observe_burn_rate_tool_call(
            s6.id,
            "function_call_output",
            {"call_id": "alert-c", "is_error": True, "output": acp_cancel_output},
        )
        small_harness.burn(s6, 6.0)
        await breaker.drain()
        assert recorded_alerts
        last_alert = recorded_alerts[-1]
        assert any(tc.tool == "run_command" and tc.status == "ok" for tc in last_alert.tool_calls)
    finally:
        set_circuit_breaker(None)


@pytest.mark.asyncio
async def test_escalation_hard_stop_marks_in_flight_calls_as_cancelled(db_uri: str) -> None:
    """Calls started after tier-1 cut and aborted by tier-2 hard-stop count as cancelled."""
    climbing = Harness(db_uri)
    root = climbing.session()
    child = climbing.session(parent=root)

    def burn_and_call_during_grace(index: int) -> None:
        if index == 1:
            climbing.burn(child, 0.4)
        if index == 2:
            # New calls started after tier-1 cut; only tier-2 _escalate marks them.
            climbing.breaker.observe_tool_call(child.id, "run_command", "late-1", "esc-1")
            climbing.breaker.observe_tool_call(child.id, "run_command", "late-2", "esc-2")
            climbing.burn(child, 0.2)

    climbing.on_sleep = burn_and_call_during_grace
    climbing.burn(child, 6.0)
    await climbing.breaker.drain(watchdogs=True)
    assert sorted(climbing.actions.stopped) == sorted([root.id, child.id])

    climbing.breaker.observe_tool_result(child.id, "esc-1", is_error=True)
    climbing.breaker.observe_tool_result(child.id, "esc-2", is_error=True)
    snap = climbing.breaker.backend.snapshot_session(root.id, 600, 120)
    assert snap is not None
    assert snap.retry.consecutive_errors == 0
    esc_recs = [r for r in snap.recent_tool_calls if r.tool_name == "run_command"]
    assert len(esc_recs) == 2
    assert all(r.cancelled and r.is_error is False for r in esc_recs)


@pytest.mark.asyncio
async def test_acp_empty_arg_status_polls_with_distinct_outputs_do_not_trip_retry_loop(
    small_harness: Harness,
) -> None:
    """Distinct non-error outputs prevent retry_loop false positives on empty-arg ACP polls."""
    from omnigent.server.circuit_breaker import set_circuit_breaker
    from omnigent.server.routes._sessions.orchestration import _observe_burn_rate_tool_call

    breaker = small_harness.breaker
    set_circuit_breaker(breaker)
    try:
        # 1) Reproduce incident 35b9b79f: 10 manage_task {} calls with distinct non-error outputs.
        poll_session = small_harness.session()
        for idx in range(10):
            await _observe_burn_rate_tool_call(
                poll_session.id,
                "function_call",
                {"name": "manage_task", "arguments": "{}", "call_id": f"mt-{idx}"},
            )
            await _observe_burn_rate_tool_call(
                poll_session.id,
                "function_call_output",
                {
                    "call_id": f"mt-{idx}",
                    "output": (
                        f"{{'result': 'Task task-{idx}: RUNNING (step {idx})', "
                        f"'stepRenderInfo': {{'title': 'task-{idx}'}}}}"
                    ),
                },
            )
            small_harness.clock.advance(10)
        await breaker.drain()
        assert breaker.fence_for_root(poll_session.id) is None
        assert small_harness.actions.interrupted == []
        assert small_harness.actions.warned == []
        snap_poll = breaker.backend.snapshot_session(poll_session.id, 600, 120)
        assert snap_poll is not None and snap_poll.retry.identical_calls == 1

        # 2) Identical args + identical non-error output 8 times STILL trips retry_loop.
        stuck_same = small_harness.session()
        for idx in range(8):
            await _observe_burn_rate_tool_call(
                stuck_same.id,
                "function_call",
                {"name": "read_file", "arguments": '{"path": "a.py"}', "call_id": f"rf-{idx}"},
            )
            await _observe_burn_rate_tool_call(
                stuck_same.id,
                "function_call_output",
                {"call_id": f"rf-{idx}", "output": "identical file contents"},
            )
        await breaker.drain()
        fence_same = breaker.fence_for_root(stuck_same.id)
        assert fence_same is not None and fence_same.signal == "retry_loop"

        # 3) Identical args + differing error outputs 8 times STILL trips retry_loop.
        stuck_err = small_harness.session()
        for idx in range(8):
            await _observe_burn_rate_tool_call(
                stuck_err.id,
                "function_call",
                {"name": "bash", "arguments": '{"cmd": "pytest"}', "call_id": f"be-{idx}"},
            )
            await _observe_burn_rate_tool_call(
                stuck_err.id,
                "function_call_output",
                {
                    "call_id": f"be-{idx}",
                    "is_error": True,
                    "output": f"Error: failed attempt {idx}",
                },
            )
        await breaker.drain()
        fence_err = breaker.fence_for_root(stuck_err.id)
        assert fence_err is not None and fence_err.signal == "retry_loop"

        # 4) Identical unanswered calls (no results yet) 8 times STILL trips retry_loop.
        stuck_pend = small_harness.session()
        for idx in range(8):
            await _observe_burn_rate_tool_call(
                stuck_pend.id,
                "function_call",
                {"name": "bash", "arguments": '{"cmd": "sleep 1"}', "call_id": f"bp-{idx}"},
            )
        await breaker.drain()
        fence_pend = breaker.fence_for_root(stuck_pend.id)
        assert fence_pend is not None and fence_pend.signal == "retry_loop"
    finally:
        set_circuit_breaker(None)


@pytest.mark.asyncio
async def test_successful_repl_wait_polls_do_not_trip_retry_loop(small_harness: Harness) -> None:
    """Waiting on a background REPL job is not a retry loop; failing waits still are."""
    from omnigent.server.circuit_breaker import set_circuit_breaker
    from omnigent.server.routes._sessions.orchestration import _observe_burn_rate_tool_call

    breaker = small_harness.breaker
    set_circuit_breaker(breaker)

    async def _wait(session_id: str, call_id: str, output: str) -> None:
        await _observe_burn_rate_tool_call(
            session_id,
            "function_call",
            {"name": "mcp__code-mode__repl", "arguments": '{"wait": 1}', "call_id": call_id},
        )
        await _observe_burn_rate_tool_call(
            session_id, "function_call_output", {"call_id": call_id, "output": output}
        )

    try:
        polling = small_harness.session()
        for idx in range(10):
            await _wait(polling.id, f"w-{idx}", "ok")
        await breaker.drain()
        assert breaker.fence_for_root(polling.id) is None
        assert small_harness.actions.warned == []

        failing = small_harness.session()
        for idx in range(8):
            await _wait(failing.id, f"f-{idx}", "Error: no script #1")
        await breaker.drain()
        fence = breaker.fence_for_root(failing.id)
        assert fence is not None and fence.signal == "retry_loop"
    finally:
        set_circuit_breaker(None)
