#!/bin/sh
# A refused or unsent permission mode shows one line in the reply; other starts show none.
set -eu
uv run --no-sync pytest -q -o addopts='' integrations/claude-cloud-acp/test_permission_mode.py
