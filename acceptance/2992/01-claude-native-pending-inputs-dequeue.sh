#!/usr/bin/env bash
# Acceptance test for #2992:
# Verify idle claude-native sessions dequeue pending_inputs without hanging on
# label retries, saturated default executor, cancelled ingest waiters, or
# unbounded WSTunnelTransport waits.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

.venv/bin/python -m pytest -v \
    tests/runner/test_claude_native_pending_inputs_dequeue.py \
    tests/runner/transports/ws_tunnel/test_transport.py \
    tests/runner/test_claude_pending_prompt_queue.py \
    tests/runner/test_server_restart_retry.py
