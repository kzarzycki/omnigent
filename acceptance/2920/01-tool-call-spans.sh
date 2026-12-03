#!/bin/sh
# Spec #2920 acceptance: per-tool-call OTel spans (omnigent.activity.tool_call)
# and 7-label low-cardinality activity counters.
set -eu

uv run --no-sync pytest -q -p no:cacheprovider \
  tests/runtime/test_activity_metrics.py \
  tests/runtime/test_usage_spans.py \
  tests/runtime/test_usage_metrics.py \
  tests/server/routes/test_usage_metrics_contract.py \
  tests/server/routes/test_usage_update_spans.py \
  tests/server/test_harness_telemetry.py

OMNIGENT_TELEMETRY_ENABLED=true uv run --no-sync python - <<'PY'
import json
from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from omnigent.runtime import activity_metrics, telemetry

reader = InMemoryMetricReader()
mp = MeterProvider(metric_readers=[reader])
exporter = InMemorySpanExporter()
tp = TracerProvider()
tp.add_span_processor(telemetry._make_session_id_processor())
tp.add_span_processor(SimpleSpanProcessor(exporter))

otel_metrics.set_meter_provider(mp)
otel_trace.set_tracer_provider(tp)
activity_metrics._instruments.cache_clear()
activity_metrics.reset_state()

labels = {
    "omnigent.role": "worker",
    "omnigent.harness": "codex-native",
    "omnigent.repo": "org/repo",
    "omnigent.project": "demo",
    "omnigent.user": "alice",
}
activity_metrics.set_session_context(
    "sess-acc-2920",
    labels=labels,
    span_attrs={"omnigent.root_session.id": "root-acc-2920", "omnigent.pr": "2920"},
    excluded=False,
)
start_ns = 1_700_000_000_000_000_000
activity_metrics.observe_tool_call(
    "sess-acc-2920",
    "Bash",
    json.dumps({"command": "SECRET_TOKEN=xyz pytest tests/unit -q"}),
    "call-acc-1",
    now=100.0,
    now_ns=start_ns,
)
elapsed = activity_metrics.observe_tool_result(
    "sess-acc-2920",
    "call-acc-1",
    is_error=True,
    now=100.3,
)
assert elapsed is not None
activity_metrics.record_usage_cost("sess-acc-2920", 0.42)

spans = exporter.get_finished_spans()
assert len(spans) == 1, f"expected 1 span, got {len(spans)}"
sp = spans[0]
assert sp.name == "omnigent.activity.tool_call"
assert sp.start_time == start_ns
assert sp.end_time == start_ns + int(elapsed * 1e9)
assert sp.status.status_code == StatusCode.ERROR
attrs = dict(sp.attributes or {})
assert attrs["omnigent.session.id"] == "sess-acc-2920"
assert attrs["omnigent.root_session.id"] == "root-acc-2920"
assert attrs["omnigent.pr"] == "2920"
assert attrs["omnigent.tool.name"] == "Bash"
assert attrs["omnigent.tool.call_id"] == "call-acc-1"
assert attrs["omnigent.activity"] == "testing"
assert attrs["omnigent.subactivity"] == "unit"
assert attrs["omnigent.tool.timed"] is True
assert attrs["omnigent.tool.is_error"] is True
assert "SECRET_TOKEN" not in json.dumps(attrs)

allowed = {
    "activity",
    "subactivity",
    "omnigent.role",
    "omnigent.harness",
    "omnigent.repo",
    "omnigent.project",
    "omnigent.user",
}
seen = set()
data = reader.get_metrics_data()
assert data is not None
for rm in data.resource_metrics:
    for sm in rm.scope_metrics:
        for m in sm.metrics:
            seen.add(m.name)
            for dp in m.data.data_points:
                assert set(dp.attributes or {}) == allowed, f"bad keys on {m.name}: {dp.attributes}"
assert seen >= {
    "omnigent.activity.calls",
    "omnigent.activity.seconds",
    "omnigent.activity.cost",
}
print("ACCEPTANCE_2920_OK")
PY
