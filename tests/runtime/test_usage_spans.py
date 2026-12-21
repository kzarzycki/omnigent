"""Contract tests for the per-update ``omnigent.usage.update`` span."""

from __future__ import annotations

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from omnigent.runtime import telemetry, usage_spans


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    """Route ``telemetry.span`` to an in-memory exporter with telemetry on."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(telemetry._make_session_id_processor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_k: provider.get_tracer("t"))
    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: True)
    usage_spans._tool_output_bytes.clear()
    return exporter


def _attrs(exporter: InMemorySpanExporter) -> list[dict[str, object]]:
    return [dict(s.attributes or {}) for s in exporter.get_finished_spans()]


def _update(growth: dict[str, object], **kw: object) -> None:
    usage_spans.record_usage_update(
        growth,  # type: ignore[arg-type]
        session_id="conv_a",
        model="gpt-5.5",
        harness=str(kw.pop("harness", "codex-native")),
        role="verifier",
        repo="o/r",
        pr="12",
        **kw,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("harness", ["codex-native", "antigravity-native"])
def test_native_update_span_carries_dimensions_and_deltas(
    spans: InMemorySpanExporter, harness: str
) -> None:
    _update(
        {
            "input_tokens": 200,
            "output_tokens": 250,
            "total_tokens": 450,
            "cache_read_input_tokens": 800,
            "cache_creation_input_tokens": 30,
            "reasoning_output_tokens": 90,
            "total_cost_usd": 0.5,
        },
        harness=harness,
        context_tokens=1000,
    )
    (span,) = spans.get_finished_spans()
    assert span.name == usage_spans.SPAN_NAME
    (a,) = _attrs(spans)
    assert a["session.id"] == "conv_a"
    assert a["omnigent.usage.cost_usd"] == pytest.approx(0.5)
    assert a["gen_ai.usage.cache_creation_input_tokens"] == 30
    assert a["omnigent.harness"] == harness
    assert (a["omnigent.role"], a["omnigent.repo"], a["omnigent.pr"]) == ("verifier", "o/r", "12")
    assert a["gen_ai.request.model"] == "gpt-5.5"
    assert a["gen_ai.usage.input_tokens"] == 200
    assert a["gen_ai.usage.cache_read_input_tokens"] == 800
    assert a["gen_ai.usage.output_tokens"] == 250
    assert a["omnigent.usage.reasoning_tokens"] == 90
    assert a["omnigent.usage.context_tokens"] == 1000
    assert a["omnigent.usage.compaction"] is False


def test_span_sum_equals_growth_and_repeat_post_emits_nothing(
    spans: InMemorySpanExporter,
) -> None:
    _update({"input_tokens": 100, "output_tokens": 10})
    _update({"input_tokens": 50, "output_tokens": 5})
    _update({"input_tokens": 0, "output_tokens": 0, "total_cost_usd": 0.0})  # repeated cumulative
    got = _attrs(spans)
    assert len(got) == 2
    assert sum(a["gen_ai.usage.input_tokens"] for a in got) == 150  # type: ignore[misc]
    assert sum(a["gen_ai.usage.output_tokens"] for a in got) == 15  # type: ignore[misc]


def test_tool_output_bytes_are_reported_once_then_reset(spans: InMemorySpanExporter) -> None:
    usage_spans.note_tool_output("conv_a", {"output": "abcd"})
    usage_spans.note_tool_output("conv_a", {"output": "é"})  # 2 bytes
    usage_spans.note_tool_output("conv_b", {"output": "zzzzzzzz"})
    _update({"input_tokens": 1})
    _update({"input_tokens": 1})
    first, second = _attrs(spans)
    assert first["omnigent.usage.tool_output_bytes"] == 6
    assert second["omnigent.usage.tool_output_bytes"] == 0


def test_compaction_flag_and_tokens_saved(spans: InMemorySpanExporter) -> None:
    _update({"input_tokens": 1}, context_tokens=200, previous_context_tokens="1000")
    _update({"input_tokens": 1}, context_tokens=900, previous_context_tokens="1000")
    compacted, normal = _attrs(spans)
    assert compacted["omnigent.usage.compaction"] is True
    assert compacted["omnigent.usage.compaction_tokens_saved"] == 800
    assert normal["omnigent.usage.compaction"] is False
    assert normal["omnigent.usage.compaction_tokens_saved"] == 0


def test_claude_native_span_carries_tokens_context_and_compaction(
    spans: InMemorySpanExporter,
) -> None:
    _update(
        {"input_tokens": 100, "output_tokens": 5},
        harness="claude-native",
        context_tokens=100,
        previous_context_tokens=1000,
    )
    (a,) = _attrs(spans)
    assert a["gen_ai.usage.input_tokens"] == 100
    assert a["gen_ai.usage.output_tokens"] == 5
    assert a["omnigent.usage.context_tokens"] == 100
    assert a["omnigent.usage.compaction"] is True
    assert a["omnigent.usage.compaction_tokens_saved"] == 900


def test_cache_creation_ttl_split_is_emitted_only_when_reported(
    spans: InMemorySpanExporter,
) -> None:
    _update(
        {
            "input_tokens": 10,
            "cache_creation_input_tokens": 70,
            "cache_creation_1h_tokens": 50,
            "cache_creation_5m_tokens": 20,
        },
        harness="claude-native",
    )
    _update({"input_tokens": 10, "cache_creation_input_tokens": 70}, harness="claude-native")
    split, plain = _attrs(spans)
    assert split["omnigent.usage.cache_creation_1h_tokens"] == 50
    assert split["omnigent.usage.cache_creation_5m_tokens"] == 20
    assert "omnigent.usage.cache_creation_1h_tokens" not in plain
    assert "omnigent.usage.cache_creation_5m_tokens" not in plain


def test_telemetry_off_emits_nothing(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: False)
    usage_spans.note_tool_output("conv_a", {"output": "abc"})
    _update({"input_tokens": 100})
    assert _attrs(spans) == []
    assert usage_spans._tool_output_bytes == {}


def test_usage_span_attaches_activity_attributes_when_present(
    spans: InMemorySpanExporter,
) -> None:
    _update({"input_tokens": 50}, activity="testing", subactivity="unit")
    _update({"input_tokens": 50})
    with_act, without_act = _attrs(spans)
    assert with_act["omnigent.activity"] == "testing"
    assert with_act["omnigent.subactivity"] == "unit"
    assert "omnigent.activity" not in without_act
    assert "omnigent.subactivity" not in without_act


def test_span_carries_active_pr_and_turn_wall_clock_split(spans: InMemorySpanExporter) -> None:
    _update(
        {"input_tokens": 10},
        active_pr="o/r#42",
        turn_split={"llm_ms": 1200, "external_wait_ms": 3400, "idle_ms": 0},
    )
    (attrs,) = _attrs(spans)
    assert attrs["omnigent.active_pr"] == "o/r#42"
    assert attrs["omnigent.turn.llm_ms"] == 1200
    assert attrs["omnigent.turn.external_wait_ms"] == 3400
    assert attrs["omnigent.turn.idle_ms"] == 0


def test_span_leaves_out_missing_or_negative_split_and_empty_active_pr(
    spans: InMemorySpanExporter,
) -> None:
    _update({"input_tokens": 10}, turn_split={"llm_ms": -5, "external_wait_ms": "x"})
    (attrs,) = _attrs(spans)
    assert "omnigent.active_pr" not in attrs
    assert not [k for k in attrs if k.startswith("omnigent.turn.")]
