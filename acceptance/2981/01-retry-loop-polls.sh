#!/usr/bin/env bash
# Deterministic acceptance check for #2981:
# ACP generic tool-call arg extraction + output-aware circuit-breaker retry_loop.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

uv run pytest \
  tests/inner/test_agy_cloud_acp.py \
  tests/server/test_burn_rate_monitor.py \
  tests/server/test_circuit_breaker.py
