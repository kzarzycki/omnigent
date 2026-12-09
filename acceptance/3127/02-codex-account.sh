#!/usr/bin/env bash
# Codex's spawn env carries USER and LOGNAME equal to the account name.
set -euo pipefail
cd "$(dirname "$0")/.."/..
git rev-parse HEAD
echo "acceptance/3127/02-codex-account.sh"
exec uv run --no-sync pytest -q -p no:cacheprovider \
  tests/test_agent_spawn_env_canary.py::test_codex_gets_user_and_logname_equal_to_the_account_name
