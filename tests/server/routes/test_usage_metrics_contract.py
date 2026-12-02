"""Every harness's usage reaches the token and cost counters with the same semantics.

Each case feeds a realistic payload through the real write path (native harnesses'
``external_session_usage`` or the relay's response usage) and reads the counters
back from an in-memory OpenTelemetry reader. ``token.type="input"`` is uncached
input, cache reads and cache creation are separate series, ``reasoning`` is "of
which" output, and cost is present for a priced turn.
"""

from __future__ import annotations

from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from omnigent.harnesses.antigravity_native import reader as agy_reader
from omnigent.harnesses.claude_native.forwarder import _cumulative_token_fields
from omnigent.harnesses.codex_native.forwarder import _session_usage_data_from_params
from omnigent.inner.acp_executor import AcpExecutor
from omnigent.llms.context_window import ModelPricing
from omnigent.runtime import _globals, usage_metrics
from omnigent.server.routes._sessions.orchestration import (
    _accumulate_session_usage,
    _persist_native_cumulative_usage,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_AGENT_ID = "0123456789abcdef0123456789abcdef"

_CLAUDE = _cumulative_token_fields(
    {
        "input_tokens": 100,
        "cache_read_input_tokens": 800,
        "cache_creation_input_tokens": 50,
        "output_tokens": 30,
    }
)
_CODEX = _session_usage_data_from_params(
    {
        "tokenUsage": {
            "total": {
                "inputTokens": 1000,
                "cachedInputTokens": 800,
                "outputTokens": 250,
                "reasoningOutputTokens": 90,
            }
        }
    }
)
# agy encodes its counts as strings; the reader's own parser turns them into the usage payload.
_AGY = {
    key: value
    for key, value in (
        agy_reader._model_usage_from_step(
            {
                "type": agy_reader._TYPE_PLANNER_RESPONSE,
                "status": agy_reader._STATUS_DONE,
                "metadata": {
                    "modelUsage": {
                        "inputTokens": "1000",
                        "outputTokens": "200",
                        "cacheReadTokens": "700",
                    }
                },
            }
        )
        or {}
    ).items()
    if key != "model"
}
_ACP = AcpExecutor._usage_from_result(
    {
        "usage": {
            "inputTokens": 120,
            "outputTokens": 40,
            "cachedReadTokens": 900,
            "cachedWriteTokens": 10,
            "costUsd": 0.2,
            "model": "acp-model",
        }
    }
)

# (harness label, how it writes, payload, expected tokens by token.type)
_CASES = [
    pytest.param(
        "claude-native",
        "native",
        {**_CLAUDE, "cumulative_cost_usd": 0.5, "model": "claude-opus-4-8"},
        {"input": 100, "cache_read": 800, "cache_creation": 50, "output": 30},
        id="claude-native",
    ),
    pytest.param(
        "codex-native",
        "native",
        {**(_CODEX or {}), "model": "gpt-5.5"},
        {"input": 200, "cache_read": 800, "output": 250, "reasoning": 90},
        id="codex-native",
    ),
    pytest.param(
        "antigravity-native",
        "native",
        {**_AGY, "model": "gemini-3"},
        {"input": 300, "cache_read": 700, "output": 200},
        id="antigravity-native",
    ),
    pytest.param(
        "acp",
        "relay",
        _ACP,
        {"input": 120, "cache_read": 900, "cache_creation": 10, "output": 40},
        id="acp",
    ),
]


@pytest.mark.parametrize(("harness", "path", "payload", "expected"), _CASES)
def test_every_harness_reports_the_same_token_semantics(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    path: str,
    payload: dict[str, Any],
    expected: dict[str, int],
) -> None:
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing_with_provider",
        lambda *a, **kw: ModelPricing(input_per_token=1e-6, output_per_token=2e-6),
    )
    for name in ("_host_store", "_agent_store", "_project_store", "_conversation_store"):
        monkeypatch.setattr(_globals, name, None)
    reader = InMemoryMetricReader()
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(
        usage_metrics.otel_metrics, "get_meter", MeterProvider(metric_readers=[reader]).get_meter
    )
    usage_metrics._instruments.cache_clear()
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(agent_id=_AGENT_ID, harness_override=harness)
    try:
        if path == "native":
            _persist_native_cumulative_usage(conv.id, payload, store)
        else:
            _accumulate_session_usage({"usage": payload}, conv.id, store)
        data = reader.get_metrics_data()
    finally:
        usage_metrics._instruments.cache_clear()

    assert data is not None
    metrics = {
        metric.name: metric.data.data_points
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    tokens = {
        p.attributes["token.type"]: p.value for p in metrics[usage_metrics.TOKENS_METRIC_NAME]
    }
    # Absence, not zero: a type the harness does not report has no series.
    assert tokens == expected
    assert {
        p.attributes["omnigent.harness"] for p in metrics[usage_metrics.TOKENS_METRIC_NAME]
    } == {harness}
    # Cost is present (reported or priced) and positive for every harness.
    assert next(p.value for p in metrics[usage_metrics.COST_METRIC_NAME]) > 0
    # Reasoning is part of output, never more.
    assert tokens.get("reasoning", 0) <= tokens["output"]
