#!/usr/bin/env bash
set -euo pipefail
uv run --no-sync pytest -q \
  tests/server/test_device_auth.py::test_is_revoked_caches_within_ttl_and_invalidates_immediately \
  tests/stores/test_host_store.py::test_online_host_ids_caches_and_invalidates_on_disconnect_and_staleness \
  tests/stores/test_conversation_store.py::test_touch_runner_liveness_debounces_and_invalidates_on_clear_and_bind \
  tests/server/test_session_live_state.py::test_touch_runner_liveness_debounces_without_advancing_not_after \
  tests/server/test_session_live_state.py::test_session_live_state_shares_store_debouncer_across_binds \
  tests/server/test_session_live_state.py::test_relay_ready_and_shutdown_handoff_force_liveness_touch \
  tests/server/test_session_live_state.py::test_debouncer_failure_release_inflight_dedupe_and_generation_guard \
  tests/server/routes/test_runner_connect_liveness_stamp.py \
  tests/server/integration/test_host_liveness_staleness_e2e.py
