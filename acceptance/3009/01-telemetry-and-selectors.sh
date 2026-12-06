#!/bin/sh
# Deterministic telemetry and affected-test selector checks for Android live voice E2E.
set -eu
unset VIRTUAL_ENV
uv run --no-sync pytest -q -o addopts='' tests/runtime/test_activity_metrics.py
uv run --no-sync bash .claude/skills/cloud-dev/test.sh
