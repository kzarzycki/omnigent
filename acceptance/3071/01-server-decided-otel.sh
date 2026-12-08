#!/bin/sh
# Spec #3071 acceptance: the server's harness_telemetry hands a host's runners
# Omnigent's own OTel export, an excluded session's runner exports nothing, and the
# server's own span and log export drops the records of a label- or project-excluded session.
set -eu
cd "$(git rev-parse --show-toplevel)"
git rev-parse HEAD
uv run --no-sync pytest -q -p no:cacheprovider \
  tests/server/test_harness_telemetry.py \
  tests/test_host_daemon_telemetry_helpers.py
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
PYTHONPATH=. uv run --no-sync python acceptance/3071/driver/server_decided_otel.py "$root"
