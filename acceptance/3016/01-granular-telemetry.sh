#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

.venv/bin/pytest -q \
  tests/db/test_migration_session_telemetry_timelines.py \
  tests/db/test_migrations_sqlite_safe.py \
  tests/server/routes/test_session_telemetry_timelines.py \
  tests/runtime/harnesses/test_tool_timestamps.py

python3 integrations/claude-cloud-acp/claude_cloud_acp.py --self-check
