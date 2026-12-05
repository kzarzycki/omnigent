#!/usr/bin/env bash
set -euo pipefail
uv run --no-sync pytest -q tests/server/test_session_read_checkout_budget.py
