#!/usr/bin/env bash
set -euo pipefail

# Acceptance check for #3068:
# - Pure ASGI _ServerMetricsMiddleware, CompiledRouteIndex, and /health?session_ids cache
# - Hot-read projection caches, SpawnTreeUsageCache, AgentCache harness/negative memo
# - SessionUpdatesHub coalescing, admin-view isolation, and bounded LRU
# - WebSocket per-message deflate default-off + opt-in
# - Audit middleware parity, route SQL budgets, and 1x/5x concurrent load benchmarks
uv run --no-sync pytest -q -p no:cacheprovider \
  tests/server/test_health_liveness.py \
  tests/server/test_hot_read_cache.py \
  tests/server/test_session_updates_hub.py \
  tests/server/test_route_index.py \
  tests/runtime/test_agent_cache.py \
  tests/server/test_audit_logging_middleware.py \
  tests/server/routes/test_session_updates_ws.py \
  tests/server/integration/test_session_conversation_read_budget.py \
  tests/test_tunnel_limits.py

uv run --no-sync python dev/benchmarks/omnigent/bench_sessions_routes.py --quick --check
uv run --no-sync python dev/benchmarks/omnigent/bench_concurrent_load.py \
  --scale 1.0 --update-ws 20 --tunnel-ws 35 --duration 12 --no-sample --check
uv run --no-sync python dev/benchmarks/omnigent/bench_concurrent_load.py \
  --scale 5.0 --update-ws 60 --tunnel-ws 60 --duration 12 --no-sample --check
