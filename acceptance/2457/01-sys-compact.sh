#!/bin/sh
# sys_compact compacts the calling session after its turn and can resume it; unsupported harnesses are refused (issue 2457).
exec uv run --no-sync pytest -q -p no:cacheprovider \
  tests/runner/test_self_control.py \
  tests/runner/test_sys_compact_tool.py \
  tests/server/integration/test_sessions_compact.py \
  tests/runner/test_app_sessions_native_events_options.py \
  -k "self_control or sys_compact or compact"
