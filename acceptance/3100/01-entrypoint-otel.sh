#!/bin/sh
# Spec #3100 acceptance: the server image's entrypoint exports as omni-server,
# bridges uvicorn.access, and drops an excluded session's spans and logs.
set -eu
cd "$(git rev-parse --show-toplevel)"
git rev-parse HEAD
uv run --no-sync pytest -q -p no:cacheprovider \
  tests/server/test_server_telemetry.py \
  tests/server/test_graceful_shutdown.py
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
PYTHONPATH=. uv run --no-sync python acceptance/3100/driver/entrypoint_otel.py "$root"
