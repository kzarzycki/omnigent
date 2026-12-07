#!/usr/bin/env bash
set -euo pipefail

# Acceptance check for #3036:
# - omnigent.server.http.request.duration registers second-scale bucket boundaries
# - Real OpenTelemetry SDK MeterProvider exports sub-second buckets and classifies samples accurately
uv run --no-sync pytest -q -p no:cacheprovider tests/server/test_performance_metrics.py
