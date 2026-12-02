"""Native usage writes emit one span per growth whose sum equals the counters."""

from __future__ import annotations

from collections import Counter

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from omnigent.runtime import usage_metrics, usage_spans
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_AGENT_ID = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize("harness", ["codex-native", "antigravity-native"])
def test_span_tokens_match_counters_for_a_native_session(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    reader = InMemoryMetricReader()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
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
        ]:
            usage_spans.note_tool_output(conv.id, {"output": "x" * 10})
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
    spans = [dict(s.attributes or {}) for s in exporter.get_finished_spans()]

    assert len(spans) == 2  # the repeated cumulative post grew nothing
    assert {s["omnigent.harness"] for s in spans} == {harness}
    assert {(s["omnigent.role"], s["omnigent.pr"]) for s in spans} == {("verifier", "7")}
    for span_key, token_type in [
        ("gen_ai.usage.input_tokens", "input"),
        ("gen_ai.usage.cache_read_input_tokens", "cache_read"),
        ("gen_ai.usage.output_tokens", "output"),
    ]:
        assert sum(int(s[span_key]) for s in spans) == counters[token_type] > 0
    assert [s["omnigent.usage.context_tokens"] for s in spans] == [1000, 3000]
    # Tool output noted before each post is reported once, then reset.
    assert [s["omnigent.usage.tool_output_bytes"] for s in spans] == [10, 10]
