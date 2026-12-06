#!/usr/bin/env bash
set -euo pipefail

# Acceptance check for #2993 (Perf PR 5, part of #2951):
# - Thread-local zstd codec reuse in omnigent/db/compression.py
# - SQL side-chat exclusion and metadata detail-blob deferral in list/watch paths
# - Fast PR document decoding, read_refresh_inputs, list gating, and single-read refresh
uv run pytest -q -p no:cacheprovider \
  tests/db/test_compression.py \
  tests/stores/test_session_pull_request_store.py \
  tests/server/test_session_pull_requests.py \
  tests/server/test_session_read_checkout_budget.py \
  tests/server/test_list_compression_pr_refresh_perf.py
