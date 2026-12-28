#!/bin/sh
# #3873: successful repl(wait=...) polls do not trip retry_loop; failing, pending and
# other repeated calls still do.
set -e
exec uv run --no-sync pytest -q -p no:randomly --reruns 0 \
  tests/server/test_retry_loop_wait_polls.py tests/server/test_circuit_breaker.py \
  tests/server/test_burn_rate_monitor.py
