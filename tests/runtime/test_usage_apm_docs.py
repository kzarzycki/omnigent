"""The APM doc and Grafana dashboard stay in sync with the telemetry code."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from omnigent.runtime import usage_metrics, usage_spans

_ROOT = Path(__file__).resolve().parents[2]
_DOC = (_ROOT / "docs" / "APM_USAGE_TELEMETRY.md").read_text()
_DASHBOARD = json.loads((_ROOT / "deploy" / "grafana" / "omnigent-usage.json").read_text())

_SPAN_ATTRS = [
    "session.id",
    "omnigent.harness",
    "omnigent.role",
    "omnigent.repo",
    "omnigent.pr",
    "gen_ai.request.model",
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.cache_read_input_tokens",
    "gen_ai.usage.cache_creation_input_tokens",
    "omnigent.usage.reasoning_tokens",
    "omnigent.usage.cost_usd",
    "omnigent.usage.tool_output_bytes",
    "omnigent.usage.context_tokens",
    "omnigent.usage.compaction",
    "omnigent.usage.compaction_tokens_saved",
]


_LABELS = {"omnigent_harness", "omnigent_role", "omnigent_repo", "omnigent_pr", "model"}


def _prom(otel_name: str, *, counter_unit: str = "") -> str:
    return otel_name.replace(".", "_") + (f"_{counter_unit}" if counter_unit else "") + "_total"


def test_doc_names_every_metric_span_and_token_type() -> None:
    assert usage_metrics.TOKENS_METRIC_NAME in _DOC
    assert usage_metrics.COST_METRIC_NAME in _DOC
    assert usage_spans.SPAN_NAME in _DOC
    for token_type in usage_metrics._TOKEN_TYPES.values():
        assert f"`{token_type}`" in _DOC, token_type


@pytest.mark.parametrize("attr", _SPAN_ATTRS)
def test_doc_span_attribute_is_emitted_by_code(attr: str) -> None:
    assert f"`{attr}`" in _DOC
    source = (_ROOT / "omnigent" / "runtime" / "usage_spans.py").read_text()
    metrics_source = (_ROOT / "omnigent" / "runtime" / "usage_metrics.py").read_text()
    telemetry_source = (_ROOT / "omnigent" / "runtime" / "telemetry.py").read_text()
    assert attr in source + metrics_source + telemetry_source


def test_doc_labels_match_metric_labels() -> None:
    source = (_ROOT / "omnigent" / "runtime" / "usage_metrics.py").read_text()
    for key in ("omnigent.harness", "omnigent.role", "omnigent.repo", "omnigent.pr", "model"):
        assert f'"{key}"' in source
        assert f"`{key}`" in _DOC


def test_dashboard_queries_use_real_metric_and_label_names() -> None:
    tokens = _prom(usage_metrics.TOKENS_METRIC_NAME)
    cost = _prom(usage_metrics.COST_METRIC_NAME, counter_unit="USD")
    exprs = [t["expr"] for p in _DASHBOARD["panels"] for t in p["targets"]]
    assert exprs
    for expr in exprs:
        names = set(re.findall(r"omnigent_usage_[A-Za-z_]+", expr))
        assert names <= {tokens, cost}, names
        for token_type in re.findall(r'token_type(?:=|=~)"([^"]+)"', expr):
            assert set(token_type.split("|")) <= set(usage_metrics._TOKEN_TYPES.values())
        for selector in re.findall(r"\{([^}]*)\}", expr):
            for name in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=~|!=|=)", selector):
                assert name in _LABELS | {"token_type"}, name
        for label in re.findall(r"by \(([^)]*)\)", expr):
            for name in (n.strip() for n in label.split(",")):
                assert name in _LABELS, name
    variables = _DASHBOARD["templating"]["list"]
    for var in variables:
        assert set(re.findall(r"omnigent_[a-z_]+", var["query"]["query"])) <= {tokens, *_LABELS}
    # The doc quotes the same Prometheus names.
    assert tokens in _DOC
    assert cost in _DOC
