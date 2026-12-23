#!/usr/bin/env bash
set -euo pipefail

# Acceptance check for #3551 (part of #2951): a policy evaluation reads the spawn
# tree's usage plus two full rows, whatever the tree's size, and still fails closed
# when the session is deleted or switched during the load.
uv run --no-sync pytest -q -p no:cacheprovider tests/runtime/policies/test_builder.py
