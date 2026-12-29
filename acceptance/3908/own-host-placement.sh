#!/bin/sh
# #3908: with no placement policy, a cloud caller starts a session on its own host; a create
# leaving that host, or whose caller's host is unknown, is refused with nothing created.
set -e
cd "$(dirname "$0")/../.."
exec uv run --no-sync pytest -q -p no:cacheprovider --reruns 0 \
  tests/server/integration/test_session_orchestration_project_placement.py \
  -k "cloud_caller_starts_a_session or leaving_the_callers_host"
