#!/bin/sh
# Spec #3081 acceptance: the server's own INFO log records, the `omnigent`
# logger's included, reach an OTLP/HTTP collector as service.name=omni-server.
set -eu
cd "$(git rev-parse --show-toplevel)"
git rev-parse HEAD
uv run --no-sync pytest -q -p no:cacheprovider tests/runtime/test_telemetry_logs.py tests/runtime/test_telemetry.py
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
PYTHONPATH=. uv run --no-sync python acceptance/3081/server_info_logs.py "$root"
