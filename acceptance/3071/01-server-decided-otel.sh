#!/bin/sh
# Spec #3071 acceptance: the server's harness_telemetry hands a host's runners
# Omnigent's own OTel export, and an excluded session's runner exports nothing.
set -eu
cd "$(git rev-parse --show-toplevel)"
git rev-parse HEAD
uv run --no-sync pytest -q -p no:cacheprovider \
  tests/server/test_harness_telemetry.py \
  tests/test_host_daemon_telemetry_helpers.py
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
PYTHONPATH=. uv run --no-sync python acceptance/3071/server_decided_otel.py "$root"
