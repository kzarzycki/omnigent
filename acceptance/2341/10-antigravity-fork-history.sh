#!/bin/sh
# #2341: antigravity-native forks carry parent conversation history via preamble
# replay, clear the preamble after delivery, strip the sentinel on mirror, and
# drop instance-scoped bridge_id labels on fork.
set -e
exec uv run --no-sync pytest -q -p no:cacheprovider -p no:randomly --reruns 0 \
  tests/test_harness_capabilities.py \
  tests/harnesses/antigravity_native/test_antigravity_native_steps.py \
  tests/inner/test_antigravity_native_executor.py \
  tests/server/routes/test_sessions_fork.py \
  tests/runner/test_app_sessions_native_terminals_runtime.py \
  tests/stores/test_conversation_store.py \
  -k "fork_history or ForkPreamble or fork_preamble or test_fork_cursor_pi_native_carry_gating or test_fork_preamble_harness_source_directive or test_auto_create_antigravity_stages_fork_preamble_from_copied_items or test_auto_create_antigravity_clears_stale_preamble_on_resume or test_instance_scoped_label_keys_match_harness_constants"
