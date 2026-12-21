"""Native usage writes emit one span per growth whose sum equals the counters."""

from __future__ import annotations

import asyncio
from collections import Counter

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from omnigent.runtime import telemetry, usage_metrics, usage_spans
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.common import _LAST_CONTEXT_TOKENS_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_AGENT_ID = "0123456789abcdef0123456789abcdef"


def _run(coro: object) -> None:
    asyncio.run(coro)  # type: ignore[arg-type]


def test_relay_usage_delta_emits_a_span_with_the_reported_context(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ACP / claude-cloud usage deltas arrive on the relay path and emit a span too."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(telemetry._make_session_id_processor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_k: provider.get_tracer("t"))
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _conv: "acp")
    usage_spans._tool_output_bytes.clear()
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="relay", agent_id=_AGENT_ID, labels={})
    orchestration._accumulate_session_usage(
        {
            "usage": {
                "input_tokens": 120,
                "output_tokens": 30,
                "total_tokens": 150,
                "cost_usd": 0.01,
                "model": "claude-sonnet-5-5",
                "context_tokens": 4321,
            }
        },
        conv.id,
        store,
        is_delta=True,
    )
    (span,) = [dict(s.attributes or {}) for s in exporter.get_finished_spans()]
    assert span["omnigent.harness"] == "acp"
    assert span["gen_ai.usage.input_tokens"] == 120
    assert span["gen_ai.usage.output_tokens"] == 30
    assert span["omnigent.usage.context_tokens"] == 4321


@pytest.mark.parametrize("harness", ["codex-native", "antigravity-native"])
def test_span_tokens_match_counters_for_a_native_session(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    reader = InMemoryMetricReader()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(telemetry._make_session_id_processor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_k: provider.get_tracer("t"))
    monkeypatch.setattr(
        usage_metrics.otel_metrics, "get_meter", MeterProvider(metric_readers=[reader]).get_meter
    )
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _conv: harness)
    usage_metrics._instruments.cache_clear()
    usage_spans._tool_output_bytes.clear()
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="spans", agent_id=_AGENT_ID, labels={"omni.role": "verifier", "omni.pr": "7"}
    )
    try:
        # Codex-style inclusive cumulative input; the third post repeats the second.
        for cum_in, cum_cache, cum_out, ctx in [
            (1000, 800, 50, 1000),
            (3000, 2500, 120, 3000),
            (3000, 2500, 120, 3000),
            (4000, 3000, 200, 400),  # context fell: a compaction
        ]:
            # Through the real hook; a non-output item adds nothing.
            _run(
                orchestration._observe_burn_rate_tool_call(
                    conv.id, "function_call_output", {"output": "x" * 10}
                )
            )
            _run(
                orchestration._observe_burn_rate_tool_call(
                    conv.id, "function_call", {"name": "t", "arguments": "y" * 99}
                )
            )
            orchestration._persist_native_cumulative_usage(
                conv.id,
                {
                    "cumulative_input_tokens": cum_in,
                    "cumulative_cache_read_input_tokens": cum_cache,
                    "cumulative_output_tokens": cum_out,
                    "cumulative_cost_usd": 1.0,
                    "context_tokens": ctx,
                    "model": "gpt-5.5",
                },
                store,
            )
            # The server stores the context label after each write.
            store.set_labels(conv.id, {_LAST_CONTEXT_TOKENS_LABEL_KEY: str(ctx)})
        data = reader.get_metrics_data()
        assert data is not None
    finally:
        usage_metrics._instruments.cache_clear()

    counters: Counter[str] = Counter()
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == usage_metrics.TOKENS_METRIC_NAME:
                    for point in metric.data.data_points:
                        counters[str((point.attributes or {})["token.type"])] += int(point.value)
    spans = [
        dict(s.attributes or {})
        for s in exporter.get_finished_spans()
        if s.name == usage_spans.SPAN_NAME
    ]

    assert len(spans) == 3  # the repeated cumulative post grew nothing
    assert {s["session.id"] for s in spans} == {conv.id}
    assert {s["omnigent.harness"] for s in spans} == {harness}
    assert {(s["omnigent.role"], s["omnigent.pr"]) for s in spans} == {("verifier", "7")}
    for span_key, token_type in [
        ("gen_ai.usage.input_tokens", "input"),
        ("gen_ai.usage.cache_read_input_tokens", "cache_read"),
        ("gen_ai.usage.output_tokens", "output"),
    ]:
        assert sum(int(s[span_key]) for s in spans) == counters[token_type] > 0
    assert [s["omnigent.usage.context_tokens"] for s in spans] == [1000, 3000, 400]
    assert [s["omnigent.usage.compaction"] for s in spans] == [False, False, True]
    assert spans[2]["omnigent.usage.compaction_tokens_saved"] == 2600
    assert sum(float(s.get("omnigent.usage.cost_usd", 0.0)) for s in spans) == pytest.approx(1.0)
    # Tool output noted before each post is reported once, then reset.
    assert [s["omnigent.usage.tool_output_bytes"] for s in spans] == [
        10,
        10,
        20,
    ]  # the no-growth repeat's 10 carries over
