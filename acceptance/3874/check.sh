#!/usr/bin/env bash
# #3874: a peer message to a fenced session is queued, not refused, and drains once the fence clears.
set -euo pipefail
cd "$(dirname "$0")/../.."
exec uv run pytest tests/server/routes/test_session_message_fenced.py -q -p no:cacheprovider
