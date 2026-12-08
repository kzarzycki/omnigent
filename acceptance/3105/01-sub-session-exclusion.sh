#!/bin/sh
# Spec #3105 acceptance: a sub-session with no project of its own follows its
# root's project exclusion, in the server's own export and in the host decision.
set -eu
cd "$(git rev-parse --show-toplevel)"
git rev-parse HEAD
uv run --no-sync pytest -q -p no:cacheprovider tests/server/test_harness_telemetry.py
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
PYTHONPATH=. uv run --no-sync python acceptance/3105/driver/sub_session_exclusion.py "$root"
