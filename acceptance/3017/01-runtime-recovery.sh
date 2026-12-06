#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/../.."

.venv/bin/pytest -q -n auto \
  tests/server/routes/test_coordinator_auto_revival.py \
  tests/server/integration/test_archive_running_children_guard.py \
  tests/server/test_turn_wedged.py \
  tests/server/test_stream_events.py \
  tests/server/test_openapi_drift.py \
  tests/server/test_openapi_live_refs.py \
  tests/server/test_openapi_numeric_formats.py \
  tests/server/routes/test_session_revival.py \
  tests/server/integration/test_sessions_archive.py \
  tests/server/test_archive_lineage_guard.py \
  tests/runner/test_session_projects.py \
  tests/tools/builtins/test_sys_session.py
