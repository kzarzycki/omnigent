"""Unit and contract tests for server-side deterministic activity OTel metrics (#2917)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from omnigent.runtime import _globals, activity_metrics, telemetry, usage_metrics, usage_spans
from omnigent.server.routes._sessions import orchestration


def _points(reader: InMemoryMetricReader) -> dict[str, list[tuple[dict[str, Any], float]]]:
    data = reader.get_metrics_data()
    if data is None:
        return {}
    return {
        metric.name: [
            (dict(p.attributes or {}), float(getattr(p, "value", 0.0)))
            for p in metric.data.data_points
        ]
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


@pytest.fixture
def metric_reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(activity_metrics.otel_metrics, "get_meter", provider.get_meter)
    activity_metrics._instruments.cache_clear()
    activity_metrics.reset_state()
    yield reader
    activity_metrics._instruments.cache_clear()
    activity_metrics.reset_state()


@pytest.mark.parametrize(
    ("name", "args", "role", "expected"),
    [
        ("Edit", {"file_path": "/repo/src/app.py"}, "worker", ("coding", "edit")),
        ("Write", {"file_path": "/repo/docs/guide.md"}, "worker", ("coding", "docs")),
        (
            "Write",
            {"file_path": "/repo/tmp/loop/pr1-v1.md"},
            "lead",
            ("loop_overhead", "orchestration"),
        ),
        ("NotebookEdit", {"notebook_path": "/repo/a.ipynb"}, "worker", ("coding", "notebook")),
        ("Read", {"file_path": "/repo/README.md"}, "worker", ("research", "read")),
        ("Grep", {"pattern": "foo"}, "worker", ("research", "search")),
        ("WebSearch", {"query": "otel"}, "worker", ("research", "web")),
        ("schedule", {"DurationSeconds": 60}, "lead", ("waiting", "sync_poll")),
        ("browser_click", {"selector": "#ok"}, "verifier", ("e2e", "browser")),
        ("sys_ask_user_question", {"question": "ok?"}, "lead", ("loop_overhead", "orchestration")),
        ("Bash", {"command": "uv run pytest -q tests/"}, "worker", ("testing", "unit")),
        ("Bash", {"command": "ruff check omnigent/"}, "worker", ("linting", "lint")),
        ("Bash", {"command": "ruff format omnigent/"}, "worker", ("linting", "format")),
        ("Bash", {"command": "pyrefly check"}, "worker", ("building", "typecheck")),
        ("Bash", {"command": "mise run build"}, "worker", ("building", "compile")),
        ("Bash", {"command": "uv sync"}, "worker", ("building", "deps")),
        ("Bash", {"command": "uv run acceptance.py 2917"}, "verifier", ("e2e", "acceptance")),
        (
            "Bash",
            {"command": "uv run mutate.py --test pytest"},
            "verifier",
            ("verifying", "mutation"),
        ),
        ("Bash", {"command": "uv run approvals.py check merge 1"}, "lead", ("verifying", "gate")),
        ("Bash", {"command": "git diff origin/mine...HEAD"}, "verifier", ("verifying", "review")),
        ("Bash", {"command": "git diff origin/mine...HEAD"}, "worker", ("research", "inspect")),
        ("Bash", {"command": "git commit -m 'msg'"}, "worker", ("loop_overhead", "git")),
        ("Bash", {"command": "gh pr view 1"}, "lead", ("loop_overhead", "forge")),
        ("Bash", {"command": "sleep 15"}, "lead", ("waiting", "sync_poll")),
        ("Bash", {"command": "sleep 5; tail test.log"}, "worker", ("testing", "detached_poll")),
        (
            "Bash",
            {"command": "sleep 5; ssh runner 'tail test.log'"},
            "worker",
            ("testing", "detached_poll"),
        ),
        (
            "Bash",
            {"command": "sleep 5; tail README.md # test.log"},
            "worker",
            ("waiting", "sync_poll"),
        ),
        (
            "Bash",
            {"command": "sleep 5 # waiting; tail test.log"},
            "worker",
            ("waiting", "sync_poll"),
        ),
        (
            "Bash",
            {"command": "sleep 5; tail README.md # don't run tests\npytest -q"},
            "worker",
            ("testing", "unit"),
        ),
        (
            "Bash",
            {"command": "cat test.py | pytest -q"},
            "worker",
            ("testing", "unit"),
        ),
        (
            "Bash",
            {"command": 'ssh runner "cat test.py | pytest -q"'},
            "worker",
            ("testing", "unit"),
        ),
        (
            "Bash",
            {"command": "pytest -q && pytest -q && playwright test"},
            "worker",
            ("e2e", "browser"),
        ),
        (
            "Bash",
            {
                "command": (
                    "cd /repo && git status && cat README.md && env CI=1 ssh runner 'pytest -q'"
                )
            },
            "worker",
            ("testing", "unit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh('cat a.py && uv run pytest -q');"}),
            "worker",
            ("testing", "unit"),
        ),
        ("UnknownCustomTool", {}, "worker", ("other", "unknown")),
    ],
)
def test_classifier_rules_compound_dominance_and_bounded_enums(
    name: str, args: Any, role: str, expected: tuple[str, str]
) -> None:
    act, sub = activity_metrics.classify_tool_call(name, args, role=role)
    assert (act, sub) == expected
    assert act in activity_metrics.ACTIVITIES
    assert sub in activity_metrics.SUBACTIVITIES


def test_counters_emit_low_cardinality_labels_and_proportional_cost(
    metric_reader: InMemoryMetricReader,
) -> None:
    labels = {
        "omnigent.role": "worker",
        "omnigent.harness": "claude-native",
        "omnigent.repo": "o/r",
        "omnigent.project": "core",
        "omnigent.user": "alice",
    }
    activity_metrics.set_session_context("s1", labels=labels, excluded=False)

    # 1) Active pytest call lasting 19.0s (+ 1.0 base floor = 20.0 weight)
    activity_metrics.observe_tool_call("s1", "Bash", {"command": "pytest -q"}, "c1", now=100.0)
    elapsed_test = activity_metrics.observe_tool_result("s1", "c1", now=119.0)
    assert elapsed_test == pytest.approx(19.0)

    # 2) Active edit call lasting 4.0s (+ 1.0 base floor = 5.0 weight)
    activity_metrics.observe_tool_call(
        "s1", "Edit", {"file_path": "/repo/app.py"}, "c2", now=120.0
    )
    elapsed_edit = activity_metrics.observe_tool_result("s1", "c2", now=124.0)
    assert elapsed_edit == pytest.approx(4.0)

    # 3) Blocking wait call lasting 60.0s — recorded under waiting.sync_poll seconds,
    #    excluded from active cost attribution when active work happened in the same turn.
    activity_metrics.observe_tool_call("s1", "schedule", {"DurationSeconds": 60}, "c3", now=130.0)
    elapsed_wait = activity_metrics.observe_tool_result("s1", "c3", now=190.0)
    assert elapsed_wait == pytest.approx(60.0)

    dominant = activity_metrics.record_usage_cost("s1", 1.00, labels=labels, excluded=False)
    assert dominant == ("testing", "unit")

    pts = _points(metric_reader)
    calls = {
        (a["activity"], a["subactivity"]): v for a, v in pts[activity_metrics.CALLS_METRIC_NAME]
    }
    secs = {
        (a["activity"], a["subactivity"]): v for a, v in pts[activity_metrics.SECONDS_METRIC_NAME]
    }
    costs = {
        (a["activity"], a["subactivity"]): v for a, v in pts[activity_metrics.COST_METRIC_NAME]
    }

    assert calls == {("testing", "unit"): 1, ("coding", "edit"): 1, ("waiting", "sync_poll"): 1}
    assert secs == {
        ("testing", "unit"): pytest.approx(19.0),
        ("coding", "edit"): pytest.approx(4.0),
        ("waiting", "sync_poll"): pytest.approx(60.0),
    }
    # 20/(20+5) = 0.80 for testing.unit, 5/25 = 0.20 for coding.edit, 0 for waiting
    assert costs == {
        ("testing", "unit"): pytest.approx(0.80),
        ("coding", "edit"): pytest.approx(0.20),
    }

    # Verify strictly low-cardinality labels (no session_id, pr, or raw command)
    for series in pts.values():
        for attrs, _ in series:
            assert set(attrs) == {
                "activity",
                "subactivity",
                "omnigent.role",
                "omnigent.harness",
                "omnigent.repo",
                "omnigent.project",
                "omnigent.user",
            }


def test_bounded_session_and_inflight_eviction(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(activity_metrics, "_MAX_TRACKED_SESSIONS", 3)
    monkeypatch.setattr(activity_metrics, "_MAX_INFLIGHT_PER_SESSION", 2)
    for sid in ("s1", "s2", "s3", "s4"):
        activity_metrics.observe_tool_call(sid, "Read", {"file_path": "a.py"}, "c1", now=1.0)
    assert list(activity_metrics._sessions) == ["s2", "s3", "s4"]

    activity_metrics.observe_tool_call("s4", "Read", {"file_path": "b.py"}, "c2", now=2.0)
    activity_metrics.observe_tool_call("s4", "Read", {"file_path": "c.py"}, "c3", now=3.0)
    assert list(activity_metrics._sessions["s4"].inflight) == ["c2", "c3"]


def test_excluded_session_and_telemetry_off_emit_nothing(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    activity_metrics.set_session_context("s_excl", labels={"omnigent.user": "bob"}, excluded=True)
    assert (
        activity_metrics.observe_tool_call("s_excl", "Bash", {"command": "pytest"}, "c1", now=1.0)
        is None
    )
    assert activity_metrics.observe_tool_result("s_excl", "c1", now=5.0) is None
    assert activity_metrics.record_usage_cost("s_excl", 2.0, excluded=True) is None
    assert _points(metric_reader) == {}

    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: False)
    assert (
        activity_metrics.observe_tool_call("s_off", "Bash", {"command": "pytest"}, "c2", now=1.0)
        is None
    )
    assert activity_metrics.record_usage_cost("s_off", 2.0) is None
    assert _points(metric_reader) == {}


@pytest.mark.asyncio
async def test_orchestration_wires_tool_calls_usage_cost_and_usage_span(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    span_exporter = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(telemetry._make_session_id_processor())
    tp.add_span_processor(SimpleSpanProcessor(span_exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_k: tp.get_tracer("t"))
    usage_metrics._instruments.cache_clear()
    usage_spans._tool_output_bytes.clear()
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: None)

    class _FakeConv:
        id = "conv_act"
        labels = {"omni.role": "verifier", "omni.repo": "o/r", "omni.pr": "42"}
        host_id = None
        agent_id = None
        project_id = None
        harness_override = "codex-native"

    class _FakeConvStore:
        def get_conversation(self, sid: str) -> Any:
            return _FakeConv() if sid == "conv_act" else None

    monkeypatch.setattr(_globals, "_conversation_store", _FakeConvStore())
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    await orchestration._observe_burn_rate_tool_call(
        "conv_act",
        "function_call",
        {
            "name": "Bash",
            "arguments": json.dumps({"command": "uv run pytest -q"}),
            "call_id": "k1",
        },
    )
    await orchestration._observe_burn_rate_tool_call(
        "conv_act",
        "function_call_output",
        {"call_id": "k1", "output": "ok"},
    )
    orchestration._record_usage_metrics(
        {"input_tokens": 100, "output_tokens": 20, "total_cost_usd": 0.42},
        model="gpt-5.5",
        conv=_FakeConv(),  # type: ignore[arg-type]
        emit_span=True,
    )

    pts = _points(metric_reader)
    assert pts[activity_metrics.CALLS_METRIC_NAME][0][1] == 1
    assert pts[activity_metrics.COST_METRIC_NAME][0][1] == pytest.approx(0.42)
    (span,) = span_exporter.get_finished_spans()
    attrs = dict(span.attributes or {})
    assert attrs["omnigent.activity"] == "testing"
    assert attrs["omnigent.subactivity"] == "unit"
    usage_metrics._instruments.cache_clear()


def test_long_tool_duration_not_truncated_and_no_stale_cost_across_usage_updates(
    metric_reader: InMemoryMetricReader,
) -> None:
    labels = {
        "omnigent.role": "worker",
        "omnigent.harness": "claude-native",
        "omnigent.repo": "o/r",
        "omnigent.project": "core",
        "omnigent.user": "alice",
    }
    activity_metrics.set_session_context("s_long", labels=labels, excluded=False)
    activity_metrics.observe_tool_call("s_long", "Bash", {"command": "pytest -q"}, "c1", now=10.0)
    elapsed = activity_metrics.observe_tool_result("s_long", "c1", now=1811.0)
    assert elapsed == pytest.approx(1801.0)

    # First usage update attributes cost to testing.unit; subsequent tool-free updates must not.
    assert activity_metrics.record_usage_cost("s_long", 0.50) == ("testing", "unit")
    assert activity_metrics.record_usage_cost("s_long", 0.50) is None
    assert activity_metrics.record_usage_cost("s_long", 0.50) is None

    pts = _points(metric_reader)
    assert pts[activity_metrics.SECONDS_METRIC_NAME][0][1] == pytest.approx(1801.0)
    assert pts[activity_metrics.COST_METRIC_NAME][0][1] == pytest.approx(0.50)


@pytest.mark.asyncio
async def test_host_telemetry_toggle_invalidates_cached_exclusion_without_per_call_db(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.server.harness_telemetry import (
        HARNESS_TELEMETRY_LABEL_KEY,
        HarnessTelemetrySetting,
        record_host_harness_telemetry,
    )

    setting = HarnessTelemetrySetting(
        endpoint="http://otel.invalid",
        headers={},
        users=frozenset(),
        repos=("secret/repo",),
        labels=frozenset(),
        projects=frozenset(),
        threads=frozenset(),
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: setting)

    conv = SimpleNamespace(
        id="conv_toggle",
        root_conversation_id="conv_toggle",
        labels={HARNESS_TELEMETRY_LABEL_KEY: "on", "omni.role": "worker"},
        host_id=None,
        agent_id=None,
        project_id=None,
        harness_override="codex-native",
    )
    lookups = 0

    class _Store:
        def get_conversation(self, sid: str) -> Any:
            nonlocal lookups
            lookups += 1
            return conv if sid == "conv_toggle" else None

        def set_labels(self, sid: str, updates: dict[str, str]) -> None:
            if sid == "conv_toggle":
                conv.labels.update(updates)

    store = _Store()
    monkeypatch.setattr(_globals, "_conversation_store", store)
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    # Two calls while host telemetry is on perform only ONE store lookup.
    await orchestration._observe_burn_rate_tool_call(
        "conv_toggle", "function_call", {"name": "Read", "arguments": "{}", "call_id": "a"}
    )
    await orchestration._observe_burn_rate_tool_call(
        "conv_toggle", "function_call", {"name": "Read", "arguments": "{}", "call_id": "b"}
    )
    assert lookups == 1

    # Host turns telemetry off -> invalidates cached context -> next call is excluded.
    class _Resp:
        def __init__(self, enabled: bool) -> None:
            self._enabled = enabled

        def json(self) -> dict[str, bool]:
            return {"harness_telemetry_enabled": self._enabled}

    record_host_harness_telemetry(conv, _Resp(False), store)  # type: ignore[arg-type]
    await orchestration._observe_burn_rate_tool_call(
        "conv_toggle",
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "c"},
    )
    assert lookups == 2
    pts = _points(metric_reader)
    assert sum(v for _, v in pts[activity_metrics.CALLS_METRIC_NAME]) == 2

    # Host turns telemetry back on -> invalidates cached context -> next call resumes tracking.
    record_host_harness_telemetry(conv, _Resp(True), store)  # type: ignore[arg-type]
    await orchestration._observe_burn_rate_tool_call(
        "conv_toggle",
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "d"},
    )
    assert lookups == 3
    pts2 = _points(metric_reader)
    assert sum(v for _, v in pts2[activity_metrics.CALLS_METRIC_NAME]) == 3


@pytest.mark.asyncio
async def test_store_label_and_project_mutations_invalidate_cached_exclusion(
    metric_reader: InMemoryMetricReader,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    from omnigent.server.harness_telemetry import HarnessTelemetrySetting
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'activity_excl.db'}")
    conv = store.create_conversation(labels={"omni.role": "worker"})
    excluded_project_id = "11111111111111111111111111111111"
    setting = HarnessTelemetrySetting(
        endpoint="http://otel.invalid",
        headers={},
        users=frozenset(),
        repos=(),
        labels=frozenset({("env", "confidential")}),
        projects=frozenset({excluded_project_id}),
        threads=frozenset(),
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: setting)
    monkeypatch.setattr(_globals, "_conversation_store", store)
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    # Initial allowed call is recorded and caches the session context.
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "c1"}
    )
    assert activity_metrics.knows_session(conv.id)
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    # Server-side admin exclusion label written via set_labels invalidates cache immediately.
    store.set_labels(conv.id, {"env": "confidential"})
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "c2"},
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    # Removing the exclusion label via delete_label resumes tracking.
    store.delete_label(conv.id, "env")
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "c3"},
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2

    # Filing into an excluded project via set_conversation_project invalidates cache.
    assert store.set_conversation_project(conv.id, excluded_project_id) is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "c4"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2

    # Unfiling from the excluded project resumes tracking.
    assert store.set_conversation_project(conv.id, None) is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "c5"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 3

    # In-flight call started before exclusion emits zero seconds once excluded before result.
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "c6"},
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 4
    store.set_labels(conv.id, {"env": "confidential"})
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call_output", {"call_id": "c6", "output": "ok"}
    )
    assert activity_metrics.SECONDS_METRIC_NAME not in _points(metric_reader)


@pytest.mark.asyncio
async def test_patch_session_labels_invalidates_activity_exclusion(
    metric_reader: InMemoryMetricReader,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Real HTTP PATCH /v1/sessions/{id} label updates invalidate cached activity exclusion."""
    import httpx

    from omnigent.server.app import create_app
    from omnigent.server.harness_telemetry import HarnessTelemetrySetting
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    db_uri = f"sqlite:///{tmp_path / 'patch_activity_excl.db'}"
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))

    class _NoopAgentCache:
        def load(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("not called")

    agent_id = "1" * 32
    agent_store.create(agent_id, "agent-1", f"{agent_id}/{'c' * 64}")
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=_NoopAgentCache(),  # type: ignore[arg-type]
    )
    conv = conv_store.create_conversation(agent_id=agent_id, labels={"omni.role": "worker"})
    setting = HarnessTelemetrySetting(
        endpoint="http://otel.invalid",
        headers={},
        users=frozenset(),
        repos=(),
        labels=frozenset({("env", "confidential")}),
        projects=frozenset(),
        threads=frozenset(),
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: setting)
    monkeypatch.setattr(_globals, "_conversation_store", conv_store)
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "p1"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.patch(
            f"/v1/sessions/{conv.id}",
            json={"labels": {"env": "confidential"}},
        )
        assert resp.status_code == 200, resp.text
        assert not activity_metrics.knows_session(conv.id)

        await orchestration._observe_burn_rate_tool_call(
            conv.id,
            "function_call",
            {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "p2"},
        )
        assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

        resp2 = await client.patch(
            f"/v1/sessions/{conv.id}",
            json={"labels": {"env": "public"}},
        )
        assert resp2.status_code == 200, resp2.text
        assert not activity_metrics.knows_session(conv.id)

        await orchestration._observe_burn_rate_tool_call(
            conv.id,
            "function_call",
            {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "p3"},
        )
        assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2


@pytest.mark.asyncio
async def test_scheduled_run_and_alternate_label_writes_invalidate_cached_exclusion(
    metric_reader: InMemoryMetricReader,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Scheduled-run, CAS, and update_conversation label mutations invalidate cached exclusion."""
    from omnigent.server.harness_telemetry import HarnessTelemetrySetting
    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'sched_activity_excl.db'}")
    conv = store.create_conversation(labels={"omni.role": "worker"})
    setting = HarnessTelemetrySetting(
        endpoint="http://otel.invalid",
        headers={},
        users=frozenset(),
        repos=(),
        labels=frozenset(
            {
                (SCHEDULED_TASK_RUN_LABEL_KEY, "run_excl"),
                ("tier", "secret"),
            }
        ),
        projects=frozenset(),
        threads=frozenset(),
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: setting)
    monkeypatch.setattr(_globals, "_conversation_store", store)
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    # Initial allowed call caches session context.
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s1"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    # Scheduled run begin sets an excluded run label -> immediately suppresses tracking.
    store.update_scheduled_run_label(conv.id, "run_excl", action="begin")
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s2"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    # Rollback restores previous (non-excluded) label -> resumes tracking.
    store.update_scheduled_run_label(conv.id, "run_excl", action="rollback")
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s3"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2

    # Begin + commit + clear_scheduled_run_label suppresses then resumes tracking.
    store.update_scheduled_run_label(conv.id, "run_excl", action="begin")
    store.update_scheduled_run_label(conv.id, "run_excl", action="commit")
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s4"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2
    assert store.clear_scheduled_run_label(conv.id, "run_excl") is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s5"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 3

    # replace_label_if (CAS insert + CAS delete) invalidates cache.
    assert store.replace_label_if(conv.id, "tier", expected=None, value="secret") is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s6"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 3
    assert store.replace_label_if(conv.id, "tier", expected="secret", value=None) is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s7"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 4

    # update_conversation_with_changes(label_updates=...) invalidates cache.
    assert (
        store.update_conversation_with_changes(conv.id, label_updates={"tier": "secret"})
        is not None
    )
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s8"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 4
