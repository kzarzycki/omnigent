#!/usr/bin/env bash
set -euo pipefail

# Acceptance check for #3037:
# - Batched subscriptions authorization (<= 12 SQL queries & 1 pool checkout for 40 targets)
# - Lightweight spawn-tree usage roll-up + pagination + stale-root + split-DB parity
# - Incremental _latest_assistant_text_from_store reverse scan + 1,000-item cap
# - Provider get_models memoization + catalog invalidation
# - Fast JSON response serialization & PATCH consolidation parity
# - Reproducible seeded-SQLite benchmark harness with SQL-budget verification
uv run --no-sync pytest -q -p no:cacheprovider \
  tests/onboarding/test_providers.py \
  tests/db/test_workspace_cache.py \
  tests/server/test_permissions.py \
  tests/stores/test_session_subscription_store.py \
  tests/server/integration/test_session_conversation_read_budget.py \
  tests/runtime/policies/test_builder.py::test_load_session_usage_tree_matches_full_tree_and_paginates

uv run --no-sync python dev/benchmarks/omnigent/bench_sessions_routes.py --quick --check
